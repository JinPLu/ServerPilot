import AppKit
import Foundation
import SwiftUI
#if canImport(Charts)
import Charts
#endif

func durationLabel(_ seconds: Int) -> String {
    if seconds <= 0 { return "\(seconds) 秒" }
    if seconds % 3_600 == 0 {
        let hours = seconds / 3_600
        return hours == 1 ? "1 小时" : "\(hours) 小时"
    }
    if seconds % 60 == 0 {
        let minutes = seconds / 60
        return minutes == 1 ? "1 分钟" : "\(minutes) 分钟"
    }
    if seconds > 3_600 {
        let hours = seconds / 3_600
        let minutes = (seconds % 3_600) / 60
        if minutes == 0 { return hours == 1 ? "1 小时" : "\(hours) 小时" }
        return "\(hours) 小时 \(minutes) 分钟"
    }
    return "\(seconds) 秒"
}


func memoryMiBLabel(_ mib: Int) -> String {
    if mib > 0, mib % 1024 == 0 {
        return "\(mib / 1024) GB"
    }
    return "\(mib) MiB"
}

@MainActor

private func endpointGPUAvailabilitySummary(
    _ endpoints: [EndpointRecord],
    store: BrokerStore
) -> (available: Int, total: Int) {
    let gpus = endpoints.flatMap { store.snapshot.gpus(for: $0) }
    let available = store.freshness == .fresh
        ? endpoints
            .filter { $0.monitorStatus == "ONLINE" }
            .flatMap { store.snapshot.gpus(for: $0) }
            .filter(\.isPubliclyAvailable)
            .count
        : 0
    return (available, gpus.count)
}

/// Inventory counts stay on per-card rows.  Delegated capacity uses the
/// one-apply cap, never pool `free_gpu_count`.  `limits` and
/// `largest_allocatable_block` exist on every group; they are not a
/// delegated signal — only `allocation == delegated` or a member
/// `schedulerCapacity` is.
@MainActor

func endpointGroupCapacitySummary(
    _ endpoints: [EndpointRecord],
    group: ServerGroupRecord?,
    store: BrokerStore
) -> String {
    let inventory = endpointGPUAvailabilitySummary(endpoints, store: store)
    let inventoryPart: String?
    if inventory.total > 0 {
        inventoryPart = store.freshness == .fresh
            ? "\(inventory.available)/\(inventory.total) 空闲"
            : "空闲未确认 · \(inventory.total) 张"
    } else {
        inventoryPart = nil
    }
    let hasOnDemand = group?.allocation == .delegated
        || endpoints.contains { $0.schedulerCapacity != nil }
    let onDemandPart: String?
    if hasOnDemand {
        if let limit = onDemandApplyLimit(group: group, endpoints: endpoints) {
            onDemandPart = "按需申请 · 一次最多 \(limit) 卡"
        } else {
            onDemandPart = "按需申请"
        }
    } else {
        onDemandPart = nil
    }
    switch (inventoryPart, onDemandPart) {
    case (let inventory?, let onDemand?):
        return "\(inventory) · \(onDemand)"
    case (let inventory?, nil):
        return inventory
    case (nil, let onDemand?):
        return onDemand
    case (nil, nil):
        return "无 GPU"
    }
}


private func onDemandApplyLimit(group: ServerGroupRecord?, endpoints: [EndpointRecord]) -> Int? {
    if let block = group?.largestAllocatableBlock { return block }
    if let leaseMax = group?.limits?.maxGPUsPerLease { return leaseMax }
    let endpointLimits = endpoints.compactMap { endpoint -> Int? in
        endpoint.schedulerCapacity?.maxGPUsPerLease ?? endpoint.schedulerCapacity?.largestFreeBlock
    }
    return endpointLimits.max()
}

/// "60 核（容器配额）".  Without the note a container's budget reads as the
/// size of the whole machine, which is the number a caller must not plan with.

func scopedFact(_ text: String, note: String?) -> String {
    guard let note else { return text }
    return "\(text)（\(note)）"
}


/// "RTX 3090": what tells two rows of a group apart, without the vendor's preamble.
func shortGPUModel(_ name: String) -> String {
    ["NVIDIA ", "GeForce "].reduce(name) { partial, prefix in
        partial.hasPrefix(prefix) ? String(partial.dropFirst(prefix.count)) : partial
    }
}


func endpointGPUModelSummary(_ gpus: [GPURecord]) -> String {
    guard !gpus.isEmpty else { return "无 GPU" }
    let names = Array(Set(gpus.map(\.name))).sorted()
    guard let first = names.first else { return "无 GPU" }
    return names.count == 1 ? first : "\(first) +\(names.count - 1) 类"
}


func endpointOverviewCPULoadFraction(endpoint: EndpointRecord) -> Double? {
    guard endpoint.monitorStatus == "ONLINE" else { return nil }
    return endpoint.recentTelemetryAverage?.cpuLoadFraction
}


func endpointOverviewMemoryFraction(endpoint: EndpointRecord) -> Double? {
    guard endpoint.monitorStatus == "ONLINE" else { return nil }
    return endpoint.recentTelemetryAverage?.memoryFraction
}


func percentageLabel(_ value: Double?) -> String {
    value.map { "\(Int(($0 * 100).rounded()))%" } ?? "—"
}

/// A busy GPU is not pressure; running out of CPU or memory is.
func endpointHighPressure(endpoint: EndpointRecord, gpus: [GPURecord]) -> Bool {
    let readings: [(ResourceMetric, Double?)] = [
        (.cpu, endpointOverviewCPULoadFraction(endpoint: endpoint)),
        (.memory, endpointOverviewMemoryFraction(endpoint: endpoint)),
    ]
    return readings.contains { metric, fraction in
        fraction.map { metric.pressure($0) != .normal } ?? false
    }
}


func endpointRequiresAttention(endpoint: EndpointRecord, gpus: [GPURecord]) -> Bool {
    endpointNeedsAttention(endpoint)
        || gpus.contains(where: gpuNeedsAttention)
        || endpointHighPressure(endpoint: endpoint, gpus: gpus)
}


/// Colour is for pressure that needs a look.  Below the threshold a bar is
/// neutral, so a row of healthy machines reads as calm rather than as green.
func metricColor(_ metric: ResourceMetric, _ fraction: Double?) -> Color {
    guard let fraction else { return DesignTokens.mutedInk }
    return pressureColor(metric.pressure(fraction))
}

/// The one palette for a reading, shared by every bar and every card's square.
func pressureColor(_ pressure: MetricPressure) -> Color {
    switch pressure {
    case .normal: DesignTokens.meterRoom
    case .warning: DesignTokens.nearFullCard
    // Not red, which is kept for a fault: a full card is a reading.
    case .critical: DesignTokens.meterFull
    }
}


func endpointNeedsAttention(_ endpoint: EndpointRecord) -> Bool {
    ["ERROR", "STALE"].contains(endpoint.monitorStatus)
}


func gpuNeedsAttention(_ gpu: GPURecord) -> Bool {
    [
        "BUSY_UNMANAGED",
        "UNKNOWN_RECOVERING",
        "UNKNOWN_STALE",
        "UNHEALTHY",
        "CONFLICT",
        "ORPHANED_BUSY",
        "MAINTENANCE"
    ].contains(gpu.state)
}

/// Older brokers can report a workload's ordinary worker replacement as a
/// process-attribution conflict.  That is distinct from a keeper or foreign
/// process conflict, both of which remain error/attention states.

func gpuHasLegacyWorkloadProcessReview(_ gpu: GPURecord) -> Bool {
    let task = gpu.taskReference?.trimmingCharacters(in: .whitespacesAndNewlines)
    return gpu.state == "CONFLICT"
        && gpu.stateReason == "lease/process attribution conflict"
        && gpu.keepalive.leaseID == nil
        && task?.isEmpty == false
}


func gpuTaskObservationLabel(_ gpu: GPURecord) -> String? {
    let task = gpu.taskReference?.trimmingCharacters(in: .whitespacesAndNewlines)
    if gpuHasLegacyWorkloadProcessReview(gpu) {
        if let task, !task.isEmpty {
            return "任务：\(task) · 观测到进程已更新"
        }
        return "任务已指派 · 观测到进程已更新"
    }
    if let task, !task.isEmpty, !gpu.isPubliclyAvailable {
        return "任务：\(task)"
    }
    if ["BUSY_UNMANAGED", "ORPHANED_BUSY"].contains(gpu.state) {
        return "观测到计算任务"
    }
    return nil
}


private func gpuStateColor(_ state: String) -> Color {
    switch state {
    case "AVAILABLE": return DesignTokens.success
    // Held is real state but not a warning, and a user-chosen accent could sit
    // anywhere on the luminance scale — a neutral keeps the graphical floor.
    case "HELD", "LEASED_IDLE", "KEEPALIVE": return DesignTokens.hold
    case "RUNNING_MANAGED": return DesignTokens.loadBlue
    case "BUSY_UNMANAGED", "ORPHANED_BUSY", "RESERVED", "MAINTENANCE": return DesignTokens.warning
    default: return DesignTokens.danger
    }
}


private func gpuStateLabel(_ state: String) -> String {
    CardVocabulary.label(forState: state)
}


func gpuPresentationLabel(_ gpu: GPURecord) -> String {
    if let publicStatus = gpu.publicStatus {
        return publicStatus
    }
    if gpuHasLegacyWorkloadProcessReview(gpu) {
        let task = gpu.taskReference?.trimmingCharacters(in: .whitespacesAndNewlines)
        return task.map { "运行中 · \($0)" } ?? "运行中 · 进程已更新"
    }
    if gpu.keepalive.state == "ERROR" {
        let reason = gpu.keepalive.reason.map(localizedStateReason) ?? "未知原因"
        return gpu.isPubliclyAvailable
            ? "空闲 · 占卡异常：\(reason)"
            : "占卡异常：\(reason)"
    }
    if gpu.state == "AVAILABLE" {
        if gpu.keepalive.desired == "ON", gpu.keepalive.cooldownRemainingSeconds > 0 {
            return "空闲 · 占卡冷却中（约 \(gpu.keepalive.cooldownMinutes) 分钟）"
        }
        return gpu.keepalive.desired == "ON"
            ? "空闲 · 占卡未运行"
            : "空闲"
    }
    if gpu.state == "KEEPALIVE" { return "空闲 · 占卡中" }
    if ["HELD", "LEASED_IDLE", "RUNNING_MANAGED"].contains(gpu.state) {
        let task = gpu.taskReference?.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let task, !task.isEmpty else { return gpuStateLabel(gpu.state) }
        return task
    }
    return gpuStateLabel(gpu.state)
}


func endpointStateIcon(_ state: String) -> String {
    switch state {
    case "ONLINE": return "server.rack"
    case "PENDING": return "hourglass"
    case "STALE": return "clock.badge.exclamationmark"
    case "ERROR": return "exclamationmark.triangle.fill"
    default: return "questionmark.diamond.fill"
    }
}

/// Only a failed probe is red. Waiting for a first answer, or working from a
/// reading that has aged out, is not the same news and is shared by every
/// remaining non-ONLINE status so the mapping lives in one table.

func endpointMonitorStatusColor(_ state: String) -> Color {
    switch state {
    case "ERROR": return DesignTokens.danger
    default: return DesignTokens.warning
    }
}

/// The footer says why the sheet is not offering a claim.

func endpointFooterMessage(_ endpoint: EndpointRecord) -> String {
    switch endpoint.monitorStatus {
    case "ONLINE": return "状态按设定周期自动更新"
    case "PENDING": return "正在进行首次连接，暂不可申请 GPU"
    default: return "当前数据已过期，暂不可申请 GPU"
    }
}


func localizedStateReason(_ reason: String) -> String {
    if reason == "no fresh telemetry after service start" {
        return "正在进行首次连接"
    }
    if reason == "GPU absent from latest complete endpoint observation" {
        return "本次更新未检测到这块 GPU"
    }
    if reason == "lease/process attribution conflict" {
        return "此前观测到的任务进程与租约绑定不匹配；请由所属任务确认当前观测，或在任务结束后归还租约"
    }
    if reason == "lease expired while a compute process remains" {
        return "资源使用记录已到期，但服务器上仍有任务运行"
    }
    if reason == "bound workload process observed" || reason == "compute process observed on assigned GPU" {
        return "已指派任务，当前检测到计算进程"
    }
    if reason == "compute process observed; admission blocked" {
        return "检测到未登记的计算进程，暂不能分配"
    }
    if reason == "exclusive lease active" {
        return "资源已分配给其他项目或任务"
    }
    if reason.hasPrefix("telemetry age "), reason.contains("exceeds stale threshold") {
        return "最近一次服务器数据已过期"
    }
    if reason.hasPrefix("reservation "), reason.contains(" is active") {
        return "预约正在生效"
    }
    return "状态需要人工确认"
}


func formattedTimestamp(_ value: String?) -> String {
    guard let value else { return "未知" }
    let parser = ISO8601DateFormatter()
    parser.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    let date = parser.date(from: value) ?? ISO8601DateFormatter().date(from: value)
    guard let date else { return "时间格式异常" }
    let formatter = DateFormatter()
    formatter.locale = Locale(identifier: "zh_CN")
    formatter.dateFormat = "M 月 d 日 HH:mm"
    return formatter.string(from: date)
}


// ---- shared across the overview, the server table and the menu bar ----

extension Notification.Name {
    static let serverPilotOpenSettings = Notification.Name("serverPilotOpenSettings")
}

/// A server group as the overview and the sidebar show it: the groups in name
/// order, then whatever is outside one.
struct ServerFleet: Identifiable {
    let id: String
    let name: String
    let servers: [EndpointRecord]

    @MainActor
    func freeCardCount(in snapshot: BrokerSnapshot) -> Int {
        servers.reduce(0) { total, endpoint in
            if let capacity = endpoint.schedulerCapacity { return total + capacity.freeGPUCount }
            guard endpoint.monitorStatus == "ONLINE" else { return total }
            return total + snapshot.gpus(for: endpoint).filter(\.isPubliclyAvailable).count
        }
    }

    @MainActor
    func totalCardCount(in snapshot: BrokerSnapshot) -> Int {
        servers.reduce(0) { total, endpoint in
            if let capacity = endpoint.schedulerCapacity {
                return total + max(capacity.freeGPUCount, snapshot.gpus(for: endpoint).count)
            }
            return total + snapshot.gpus(for: endpoint).count
        }
    }

    @MainActor
    func hasOnlineServer(in snapshot: BrokerSnapshot) -> Bool {
        servers.contains { $0.monitorStatus == "ONLINE" }
    }
}

func serverFleets(in snapshot: BrokerSnapshot) -> [ServerFleet] {
    let shown = snapshot.operationalEndpoints.filter {
        !snapshot.gpus(for: $0).isEmpty || $0.schedulerCapacity != nil || !$0.nodes.isEmpty
    }
    let grouped = Dictionary(grouping: shown) { snapshot.serverGroup(for: $0)?.id ?? "" }
    var fleets = snapshot.serverGroups
        .sorted { $0.displayName.localizedStandardCompare($1.displayName) == .orderedAscending }
        .compactMap { group in
            grouped[group.id].map { ServerFleet(id: group.id, name: group.displayName, servers: $0) }
        }
    if let loose = grouped[""] {
        fleets.append(ServerFleet(id: "", name: "未分组", servers: loose))
    }
    return fleets
}

/// The words that answer "can I ask this machine for a GPU", wherever a server
/// is named: what it is doing, then how many cards are still free, because one
/// conflicted GPU must never hide the rest.  A scheduler endpoint has no local
/// inventory and is not a CPU node.
///
/// Unreachable is not one thing: a stale local snapshot is this machine's
/// loopback hop, not the remote server, and monitorLabel already carries the
/// distinct words for a first connection, a late reading and a failed probe.
struct ServerStatus {
    enum Tone { case free, working, held, attention, fault, quiet }

    let word: String
    let tone: Tone

    init(endpoint: EndpointRecord, gpus: [GPURecord], group: ServerGroupRecord?, isSnapshotFresh: Bool) {
        guard isSnapshotFresh else {
            word = "本机未更新"
            tone = .fault
            return
        }
        guard endpoint.monitorStatus == "ONLINE" else {
            word = endpoint.monitorLabel
            tone = ["ERROR", "STALE"].contains(endpoint.monitorStatus) ? .fault : .attention
            return
        }
        if endpoint.schedulerCapacity != nil || group?.allocation == .delegated {
            let limit = group?.largestAllocatableBlock
                ?? group?.limits?.maxGPUsPerLease
                ?? endpoint.schedulerCapacity?.maxGPUsPerLease
                ?? endpoint.schedulerCapacity?.largestFreeBlock
            word = limit.map { "按需申请 · 一次最多 \($0) 卡" } ?? "按需申请"
            let hasCapacity = endpoint.schedulerCapacity.map { $0.freeGPUCount > 0 }
                ?? ((group?.largestAllocatableBlock ?? 0) > 0)
            tone = hasCapacity ? .free : .quiet
            return
        }
        guard !gpus.isEmpty else {
            word = "CPU 节点"
            tone = .quiet
            return
        }
        // The state that needs a person most, in the one vocabulary agents read too.
        let order = ["CONFLICT", "ORPHANED_BUSY", "BUSY_UNMANAGED", "HELD", "LEASED_IDLE", "RUNNING_MANAGED"]
        let state = order.first { candidate in gpus.contains { $0.state == candidate } }
        let free = gpus.filter(\.isPubliclyAvailable).count
        if state == nil, free > 0 {
            if endpoint.keepalive.hasError {
                word = "空闲 · 占卡异常"
                tone = .fault
            } else if endpoint.keepalive.isInCooldown {
                word = "空闲 · 占卡冷却（约 \(endpoint.keepalive.cooldownMinutes) 分）"
                tone = .free
            } else {
                word = "空闲"
                tone = .free
            }
            return
        }
        let label = CardVocabulary.label(forState: state ?? gpus.first?.state ?? "UNKNOWN_STALE")
        if endpoint.keepalive.hasError, free > 0 {
            word = "\(label) · 占卡异常"
            tone = .fault
            return
        }
        word = free > 0 ? "\(label) · \(free) 张空闲" : label
        switch state {
        case "RUNNING_MANAGED": tone = .working
        case "HELD", "LEASED_IDLE": tone = .held
        case nil: tone = .fault
        default: tone = .attention
        }
    }

    var color: Color {
        switch tone {
        case .free: DesignTokens.success
        case .working: DesignTokens.loadBlue
        case .held: DesignTokens.hold
        case .attention: DesignTokens.warning
        case .fault: DesignTokens.danger
        case .quiet: DesignTokens.mutedInk
        }
    }

    /// The dot carries the state; the word beside it stays quiet unless something broke.
    var wordColor: Color {
        tone == .fault ? DesignTokens.danger : DesignTokens.mutedInk
    }
}

/// What a machine is doing, in one line, for the corner of its overview tile.
struct ServerActivity {
    let primary: String
    let color: Color

    init(
        endpoint: EndpointRecord,
        gpus: [GPURecord],
        leases: [LeaseRecord],
        status: ServerStatus,
        isSnapshotFresh: Bool
    ) {
        if !isSnapshotFresh || status.tone == .fault {
            primary = status.word
            color = DesignTokens.danger
        } else if let lease = leases.first(where: { $0.runtimeState == "RUNNING" }) ?? leases.first {
            let task = lease.taskReference ?? lease.purpose ?? "未命名任务"
            primary = leases.count > 1 ? "\(task) · 另 \(leases.count - 1) 项" : task
            color = DesignTokens.ink
        } else if status.tone == .attention {
            primary = status.word
            // Someone else's job is a fact to read; a conflict is one to act on.
            color = gpus.contains { ["CONFLICT", "ORPHANED_BUSY"].contains($0.state) }
                ? status.color
                : DesignTokens.ink
        } else if endpoint.keepalive.isActive || endpoint.keepalive.isTransitioning {
            primary = "空闲"
            color = DesignTokens.mutedInk
        } else if let capacity = endpoint.schedulerCapacity {
            primary = "\(capacity.freeGPUCount) 张空闲"
            color = DesignTokens.mutedInk
        } else {
            primary = status.word
            color = DesignTokens.mutedInk
        }
    }
}

/// How long ago this host last reported, nil when it never has.
func lastReadingAge(_ endpoint: EndpointRecord) -> String? {
    let node = endpoint.resourceNodes.first { $0.id == "self" }
    guard let seconds = secondsSince(node?.observedAt) else { return nil }
    if seconds < 3600 { return "\(max(seconds / 60, 1)) 分钟前" }
    return seconds < 172_800 ? "\(seconds / 3600) 小时前" : "\(seconds / 86400) 天前"
}

/// Whether the host answers, which is all a row's dot says.
func endpointConnectionColor(_ endpoint: EndpointRecord, isSnapshotFresh: Bool) -> Color {
    guard isSnapshotFresh else { return DesignTokens.mutedInk }
    if endpoint.monitorStatus == "ONLINE" { return DesignTokens.success }
    return endpointNeedsAttention(endpoint) ? DesignTokens.danger : DesignTokens.mutedInk
}

/// Slurm's node words in the vocabulary the rest of the App uses.
func schedulerNodeStateLabel(_ state: String) -> String {
    let base = state.lowercased().trimmingCharacters(in: CharacterSet(charactersIn: "*~#!%$@^-+"))
    switch base {
    case "idle": return "空闲"
    case "mix", "mixed": return "部分占用"
    case "alloc", "allocated": return "已占满"
    case "comp", "completing": return "正在收尾"
    case "drain", "drng", "draining", "drained": return "维护中"
    case "down", "fail", "failing", "maint", "reserved", "resv": return "不可用"
    default: return state
    }
}

func secondsSince(_ timestamp: String?) -> Int? {
    guard let timestamp else { return nil }
    let parser = ISO8601DateFormatter()
    parser.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    guard let date = parser.date(from: timestamp) ?? ISO8601DateFormatter().date(from: timestamp) else { return nil }
    return max(0, Int(Date().timeIntervalSince(date)))
}

/// "3 小时 5 分": how long something has been going, to the minute.
func elapsedLabel(_ seconds: Int) -> String {
    let minutes = seconds / 60
    if minutes < 60 { return "\(max(minutes, 1)) 分钟" }
    let hours = minutes / 60
    if hours >= 48 { return "\(hours / 24) 天" }
    return minutes % 60 == 0 ? "\(hours) 小时" : "\(hours) 小时 \(minutes % 60) 分"
}

/// A quiet line of recent values.  A gap in the data breaks the line.
struct Sparkline: View {
    let points: [Double?]
    var color: Color = DesignTokens.quietBar
    var lineWidth: CGFloat = 1.5

    var body: some View {
        GeometryReader { proxy in
            Path { path in
                guard points.count > 1 else { return }
                let step = proxy.size.width / CGFloat(points.count - 1)
                var drawing = false
                for (index, value) in points.enumerated() {
                    guard let value else {
                        drawing = false
                        continue
                    }
                    let point = CGPoint(
                        x: CGFloat(index) * step,
                        y: proxy.size.height * (1 - CGFloat(min(max(value, 0), 1)))
                    )
                    if drawing {
                        path.addLine(to: point)
                    } else {
                        path.move(to: point)
                        drawing = true
                    }
                }
            }
            .stroke(color, style: StrokeStyle(lineWidth: lineWidth, lineCap: .round, lineJoin: .round))
        }
        .accessibilityHidden(true)
    }
}
