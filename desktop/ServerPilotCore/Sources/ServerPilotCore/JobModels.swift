import Foundation

/// A command handed to ServerPilot's queue: it runs, unattended, when its
/// cards are free, and gives them back when it exits.
public struct JobRecord: Identifiable, Equatable, Sendable {
    public let id: String
    public let task: String
    public let projectID: String
    public let actorID: String
    public let batchID: String
    public let state: String
    public let command: String
    public let gpuCount: Int
    public let gpuMin: Int
    public let gpuMax: Int
    public let durationSeconds: Int?
    /// Where it runs, or where the plan puts it while it waits.
    public let serverGroupID: String?
    public let serverID: String?
    public let leaseID: String?
    public let position: Int?
    public let submittedAt: Date?
    public let startedAt: Date?
    public let endedAt: Date?
    public let expectedStart: Date?
    public let reportedProgress: Double?
    public let progressLabel: String?
    public let exitCode: Int?
    public let endReason: String?
    public let logPath: String?
    /// Tasks that must succeed before this one starts, and those not yet done.
    public let after: [String]
    public let waitingFor: [String]
    /// Which run this is; above one means an earlier run failed and it was queued again.
    public let attempt: Int
    public let retries: Int
    /// When this Mac last heard from the server whose queue has the job.
    public let syncedAt: Date?

    public init?(raw: [String: Any]) {
        guard let id = raw.string("job_id"), let task = raw.string("task"), let projectID = raw.string("project_id") else {
            return nil
        }
        self.id = id
        self.task = task
        self.projectID = projectID
        self.actorID = raw.string("actor_id") ?? "agent"
        self.batchID = raw.string("batch_id") ?? id
        self.state = raw.string("state") ?? "queued"
        self.command = raw.string("command") ?? ""
        self.gpuMin = raw.optionalInt("gpu_min") ?? 1
        self.gpuMax = raw.optionalInt("gpu_max") ?? gpuMin
        self.gpuCount = raw.optionalInt("gpu_count") ?? gpuMin
        self.durationSeconds = raw.optionalInt("duration_seconds")
        self.serverGroupID = raw.string("server_group_id")
        self.serverID = raw.string("server_id")
        self.leaseID = raw.string("lease_id")
        self.position = raw.optionalInt("position")
        self.submittedAt = JobRecord.date(raw.string("submitted_at"))
        self.startedAt = JobRecord.date(raw.string("started_at"))
        self.endedAt = JobRecord.date(raw.string("ended_at"))
        self.expectedStart = JobRecord.date(raw.string("expected_start"))
        self.reportedProgress = raw.optionalDouble("reported_progress")
        self.progressLabel = raw.string("progress_label")
        self.exitCode = raw.optionalInt("exit_code")
        self.endReason = raw.string("end_reason")
        self.logPath = raw.string("log_path")
        self.after = raw["after"] as? [String] ?? []
        self.waitingFor = raw["waiting_for"] as? [String] ?? []
        self.attempt = raw.optionalInt("attempt") ?? 1
        self.retries = raw.optionalInt("retries") ?? 0
        self.syncedAt = JobRecord.date(raw.string("synced_at"))
    }

    public var isQueued: Bool { state == "queued" }
    public var isRunning: Bool { ["starting", "running", "stopping"].contains(state) }
    public var hasEnded: Bool { endedAt != nil }

    /// A queued job with a flexible card range shows its range until it claims cards.
    public var gpuCountLabel: String {
        if isQueued && gpuMax > gpuMin {
            return "\(gpuMin)–\(gpuMax) 张卡"
        }
        return "\(gpuCount) 张卡"
    }

    public var stateLabel: String {
        switch state {
        case "queued": return position.map { "排队 #\($0)" } ?? "排队中"
        case "starting": return "启动中"
        case "running": return "运行中"
        case "stopping": return "正在停止"
        case "succeeded": return "已完成"
        case "failed": return "失败"
        case "cancelled": return "已取消"
        case "lost": return "失联"
        case "skipped": return "已跳过"
        default: return state
        }
    }

    /// How far a running job is: self-reported progress takes precedence over time.
    /// Nil when neither progress nor a duration was given.
    public func progress(at now: Date) -> Double? {
        if state == "succeeded" { return 1 }
        guard isRunning else { return nil }
        if let reportedProgress {
            return min(max(reportedProgress, 0), 1)
        }
        guard let startedAt, let durationSeconds, durationSeconds > 0 else { return nil }
        return min(max(now.timeIntervalSince(startedAt) / Double(durationSeconds), 0), 1)
    }

    /// Past the time it said it needs, and still running.
    public func isOverdue(at now: Date) -> Bool {
        guard isRunning, let startedAt, let durationSeconds else { return false }
        return now.timeIntervalSince(startedAt) > Double(durationSeconds)
    }

    public var expectedEnd: Date? {
        guard let durationSeconds, let start = startedAt ?? expectedStart else { return nil }
        return start.addingTimeInterval(Double(durationSeconds))
    }

    static func date(_ value: String?) -> Date? {
        guard let value else { return nil }
        let fractional = ISO8601DateFormatter()
        fractional.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return fractional.date(from: value) ?? ISO8601DateFormatter().date(from: value)
    }
}

/// One server's cards over time, as the Tasks page draws it: a row per card,
/// work as blocks along it.
public struct TaskLane: Identifiable, Equatable, Sendable {
    public enum Kind: Equatable, Sendable {
        /// An agent's or a person's task, holding cards it was given.
        case task
        /// A queued job that has started.
        case running
        /// A queued job waiting for its turn, drawn where the plan puts it.
        case queued
    }

    public struct Block: Identifiable, Equatable, Sendable {
        public let id: String
        public let title: String
        public let kind: Kind
        public let start: Date
        /// Nil when it declared no end: it runs past the edge.
        public let end: Date?
        public let rows: [Int]
        public let jobID: String?
    }

    public let id: String
    public let cardCount: Int
    public let blocks: [Block]

    /// Every server that holds or will hold work, with its work laid on its cards.
    ///
    /// A started lease sits on the rows of the very cards it holds. A queued
    /// job has no cards yet, only a count, so it takes the first rows that are
    /// free over its whole window; that is a picture of the plan, not a
    /// promise of which cards.
    public static func lanes(
        gpus: [GPURecord],
        leases: [LeaseRecord],
        jobs: [JobRecord],
        now: Date,
        horizon: TimeInterval
    ) -> [TaskLane] {
        let gpusByID = Dictionary(gpus.map { ($0.id, $0) }, uniquingKeysWith: { first, _ in first })
        let cardsByServer = Dictionary(grouping: gpus, by: \.endpointID)
        let jobsByLease = Dictionary(jobs.compactMap { job in job.leaseID.map { ($0, job) } }, uniquingKeysWith: { first, _ in first })
        var blocksByServer: [String: [Block]] = [:]

        // A queue's idle hold is where its waiting jobs are drawn, so it is not drawn itself.
        for lease in leases where lease.queueServerID == nil {
            let held = lease.gpuIDs.compactMap { gpusByID[$0] }
            let job = jobsByLease[lease.id]
            for (server, cards) in Dictionary(grouping: held, by: \.endpointID) {
                let start = job?.startedAt ?? JobRecord.date(lease.issuedAt) ?? now
                let declared = job?.durationSeconds ?? lease.declaredDurationSeconds
                blocksByServer[server, default: []].append(Block(
                    id: "\(lease.id)-\(server)",
                    title: job?.task ?? lease.taskReference ?? lease.purpose ?? "未命名任务",
                    kind: job == nil ? .task : .running,
                    start: start,
                    end: declared.map { start.addingTimeInterval(Double($0)) },
                    rows: cards.map(\.index).sorted(),
                    jobID: job?.id
                ))
            }
        }

        let limit = now.addingTimeInterval(horizon)
        for job in jobs where job.isQueued {
            guard let server = job.serverID, let start = job.expectedStart, start < limit else { continue }
            let rowsOnServer = (cardsByServer[server] ?? []).map(\.index).sorted()
            let end = job.expectedEnd
            let taken = blocksByServer[server, default: []].filter { overlaps($0, start: start, end: end) }.flatMap(\.rows)
            let free = rowsOnServer.filter { !taken.contains($0) }
            // Too few rows look free when a block above ran past its own
            // estimate; the job still needs its whole count, so draw all of it.
            let rows = free.count >= job.gpuCount ? Array(free.prefix(job.gpuCount)) : Array(rowsOnServer.prefix(job.gpuCount))
            blocksByServer[server, default: []].append(Block(
                id: job.id, title: job.task, kind: .queued, start: start, end: end, rows: rows, jobID: job.id
            ))
        }

        return blocksByServer.keys.sorted().map { server in
            TaskLane(
                id: server,
                cardCount: max(cardsByServer[server]?.count ?? 0, (blocksByServer[server]?.flatMap(\.rows).max() ?? -1) + 1),
                blocks: blocksByServer[server] ?? []
            )
        }
    }

    private static func overlaps(_ block: Block, start: Date, end: Date?) -> Bool {
        let blockEnds = block.end ?? .distantFuture
        let ends = end ?? .distantFuture
        return block.start < ends && start < blockEnds
    }
}
