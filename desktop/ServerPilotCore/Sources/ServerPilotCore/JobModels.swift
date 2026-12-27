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

    let version: String?
    let pendingAction: String?
    let offlineReady: Bool
    let syncError: Bool
    let waitReason: String?
    let controlChanged: Bool
    let stopUnverified: Bool
    let moving: Bool
    let projectChangePending: Bool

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
        self.version = raw.string("version")
        let delivery = raw.string("delivery")
        self.pendingAction = raw.string("pending_action")
        self.syncError = raw.string("sync_error")?.isEmpty == false
        self.waitReason = raw.string("blocked_by") ?? raw.string("wait_reason")
        self.controlChanged = raw.string("control_result") == "job_changed"
        self.stopUnverified = raw.string("control_result") == "stop_unverified"
        self.moving = raw.string("moving_to") != nil
        self.projectChangePending = raw.bool("project_change_pending", default: false)
        self.offlineReady = raw.bool("offline_ready", default: false)
            && ["received", "running"].contains(delivery) && pendingAction == nil
    }

    public var isQueued: Bool { state == "queued" }
    public var isRunning: Bool { ["starting", "running", "stopping"].contains(state) }
    public var hasEnded: Bool { endedAt != nil }

    enum Control: String {
        case cancelWaiting = "cancel_waiting"
        case stopRunning = "stop_running"

        var label: String { self == .cancelWaiting ? "取消排队" : "停止作业" }
    }

    var control: Control? {
        guard !hasEnded, pendingAction == nil, !moving, version?.isEmpty == false, attempt > 0 else { return nil }
        switch state {
        case "queued": return .cancelWaiting
        case "running": return .stopRunning
        default: return nil
        }
    }

    var waitingLabel: String? {
        if moving { return "正在重新分配服务器" }
        if pendingAction == "replace" { return "等待服务器确认修改" }
        if pendingAction == "reorder" { return "等待服务器确认顺序" }
        switch waitReason {
        case "dependency": return "等待前置作业"
        case "capacity": return "等待空闲资源"
        case "placement": return "等待分配服务器"
        case "sync": return "等待服务器同步"
        case "project_quota": return "已达到项目并发上限"
        case "project_expired": return "项目委托已过期"
        case "project_cleared": return "项目委托已撤销"
        case "project_scope": return "目标不在项目委托范围内"
        case "project_queue_disabled": return "项目未允许托管"
        default: return nil
        }
    }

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

/// Only live work belongs in the snapshot shared by every window and menu.
struct JobSections: Equatable, Sendable {
    let records: [JobRecord]
    let leaseIDs: Set<String>
    let running: [JobRecord]
    let queued: [JobRecord]
    let activeByID: [String: JobRecord]

    init(_ jobs: [JobRecord]) {
        records = jobs.filter { !$0.hasEnded && ($0.isRunning || $0.isQueued) }
        leaseIDs = Set(records.compactMap(\.leaseID))
        running = records.filter(\.isRunning)
        queued = records.filter(\.isQueued)
            .sorted { ($0.position ?? .max) < ($1.position ?? .max) }
        activeByID = Dictionary(records.map { ($0.id, $0) }, uniquingKeysWith: { first, _ in first })
    }

    static func == (lhs: Self, rhs: Self) -> Bool { lhs.records == rhs.records }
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
