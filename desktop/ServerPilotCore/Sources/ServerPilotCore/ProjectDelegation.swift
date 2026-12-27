import Foundation

/// The desktop reviews existing grants. Only an observed grant can be revoked.
struct ProjectDelegation: Identifiable, Equatable, Sendable {
    enum Status: String, Sendable {
        case none, active, expired, cleared
    }

    let id: String
    let revision: Int
    let status: Status
    let groups: [String]
    let maxGPUs: Int?
    let allowQueue: Bool
    let expiresAt: Date?
    let usedGPUs: Int
    let pendingCount: Int

    init?(raw: [String: Any]) {
        guard let id = raw.string("project"), !id.isEmpty,
              let revision = raw.optionalInt("revision"), revision >= 0,
              let status = Status(rawValue: raw.string("state") ?? ""),
              let groups = raw["groups"] as? [String],
              let queued = raw["queued"] as? [[String: Any]] else { return nil }
        self.id = id
        self.revision = revision
        self.status = status
        self.groups = groups.sorted()
        self.maxGPUs = raw.optionalInt("max_gpus")
        self.allowQueue = raw.bool("allow_queue", default: false)
        self.expiresAt = JobRecord.date(raw.string("expires_at"))
        self.usedGPUs = raw.int("used_gpus")
        self.pendingCount = queued.filter { $0.bool("pending", default: false) }.count
        guard raw.string("expires_at") == nil || expiresAt != nil,
              status != .active || (revision > 0 && (maxGPUs ?? 0) > 0) else { return nil }
    }

    var needsReview: Bool {
        status == .active || (status != .none && pendingCount > 0)
    }

    var revocation: [String: Any]? {
        guard status == .active else { return nil }
        return ["action": "clear", "project": id, "expected_revision": revision]
    }
}
