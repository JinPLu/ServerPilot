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
        case "stopping": return startedAt == nil ? "取消中" : "正在停止"
        case "succeeded": return "已完成"
        case "failed": return "失败"
        case "cancelled": return "已取消"
        case "lost": return "失联"
        case "skipped": return "已跳过"
        default: return state
        }
    }

    /// How far a running job is: self-reported progress takes precedence over time.
    /// An elapsed estimate is no longer reliable past its declared duration.
    public func progress(at now: Date) -> Double? {
        if state == "succeeded" { return 1 }
        guard isRunning else { return nil }
        if let reportedProgress {
            return min(max(reportedProgress, 0), 1)
        }
        guard let startedAt, let durationSeconds, durationSeconds > 0, !isOverdue(at: now) else { return nil }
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

    private static let fractional = Date.ISO8601FormatStyle(includingFractionalSeconds: true)
    private static let wholeSeconds = Date.ISO8601FormatStyle()

    static func date(_ value: String?) -> Date? {
        guard let value else { return nil }
        return (try? fractional.parse(value)) ?? (try? wholeSeconds.parse(value))
    }
}

/// Build the sidebar, live queue and recent results once per snapshot. The clock
/// that advances running jobs never has to sort finished work.
struct JobSections: Equatable, Sendable {
    let records: [JobRecord]
    let leaseIDs: Set<String>
    let running: [JobRecord]
    let queued: [JobRecord]
    let activeByID: [String: JobRecord]
    let history: JobHistory

    init(_ records: [JobRecord]) {
        self.records = records
        leaseIDs = Set(records.compactMap(\.leaseID))
        running = records.filter { !$0.hasEnded && $0.isRunning }
        queued = records.filter { !$0.hasEnded && $0.isQueued }
            .sorted { ($0.position ?? .max) < ($1.position ?? .max) }
        activeByID = Dictionary((running + queued).map { ($0.id, $0) }, uniquingKeysWith: { first, _ in first })
        history = JobHistory(ended: records.filter(\.hasEnded))
    }

    static func == (lhs: Self, rhs: Self) -> Bool { lhs.records == rhs.records }
}

struct JobHistory: Equatable, Sendable {
    enum Filter: CaseIterable, Sendable {
        case all, succeeded, failed, other

        init(state: String) {
            switch state {
            case "succeeded": self = .succeeded
            case "failed", "lost": self = .failed
            default: self = .other
            }
        }
    }

    struct Page {
        static let size = 15
        let rows: ArraySlice<JobRecord>
        let number: Int
        let pageCount: Int
    }

    let jobs: [JobRecord]
    private let counts: [Filter: Int]

    init(ended: [JobRecord]) {
        jobs = ended.sorted { ($0.endedAt ?? .distantPast) > ($1.endedAt ?? .distantPast) }
        counts = ended.reduce(into: [.all: ended.count]) { counts, job in
            counts[Filter(state: job.state), default: 0] += 1
        }
    }

    func count(_ filter: Filter) -> Int { counts[filter, default: 0] }

    func page(_ requested: Int, filter: Filter, search: String) -> Page {
        let query = search.trimmingCharacters(in: .whitespacesAndNewlines)
        let matches = filter == .all && query.isEmpty ? jobs : jobs.filter { job in
            (filter == .all || filter == Filter(state: job.state))
                && (query.isEmpty || job.task.localizedStandardContains(query) || job.projectID.localizedStandardContains(query))
        }
        let pageCount = max(1, (matches.count + Page.size - 1) / Page.size)
        let number = min(max(requested, 1), pageCount)
        let start = (number - 1) * Page.size
        return Page(rows: matches[start..<min(start + Page.size, matches.count)], number: number, pageCount: pageCount)
    }
}

/// A server's timeline has one row per task and a bounded queue preview.
public struct TaskLane: Identifiable, Equatable, Sendable {
    static let previewLimit = 5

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
        /// Nil when there is no reliable end time.
        public let end: Date?
        /// Only a lease identifies actual cards. Queued jobs have none yet.
        public let gpuIDs: [String]
        public let jobID: String?
    }

    public let id: String
    public let cardCount: Int
    public let queuedCount: Int
    public let blocks: [Block]

    /// Jobs arrive in queue order. Count all assigned jobs, including those
    /// without a start estimate, but only draw the next few in the window.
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
        for lease in leases where lease.isCurrentWorkload && lease.queueServerID == nil {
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
                    end: declared.map { start.addingTimeInterval(Double($0)) }.flatMap { $0 > now ? $0 : nil },
                    gpuIDs: cards.map(\.id),
                    jobID: job?.id
                ))
            }
        }

        let limit = now.addingTimeInterval(horizon)
        var queued: [String: Int] = [:]
        var previewed: [String: Int] = [:]
        for job in jobs where job.isQueued {
            guard let server = job.serverID else { continue }
            queued[server, default: 0] += 1
            guard previewed[server, default: 0] < previewLimit,
                  let start = job.expectedStart, start >= now, start < limit else { continue }
            previewed[server, default: 0] += 1
            blocksByServer[server, default: []].append(Block(
                id: job.id, title: job.task, kind: .queued, start: start, end: job.expectedEnd, gpuIDs: [], jobID: job.id
            ))
        }

        return blocksByServer.keys.sorted().map { server in
            TaskLane(
                id: server,
                cardCount: cardsByServer[server]?.count ?? 0,
                queuedCount: queued[server, default: 0],
                blocks: blocksByServer[server] ?? []
            )
        }
    }
}
