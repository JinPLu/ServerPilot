import AppKit
import SwiftUI

/// One pass through the selected group supplies the filters, sections,
/// bulk selection and footer. A scheduler still counts as one server.
struct ServerTable {
    private(set) var counts: [EndpointFilter: Int] = [:]
    private(set) var endpoints: [EndpointRecord] = []
    private(set) var scopeCount = 0
    private(set) var sections: [Section] = []

    struct Section: Identifiable {
        let group: ServerGroupRecord?
        let showsHeader: Bool
        var endpoints: [EndpointRecord] = []
        var rows: [ServerRow] = []
        var id: String { group?.id ?? "" }
    }

    init(snapshot: BrokerSnapshot, fresh: Bool, groupID: String?, grouped: Bool, selecting: Bool,
         search: String, filter: EndpointFilter, sort: EndpointSort, direction: EndpointSortDirection) {
        let query = search.trimmingCharacters(in: .whitespacesAndNewlines)
        let groups = Dictionary(snapshot.serverGroups.map { ($0.id, $0) }, uniquingKeysWith: { first, _ in first })
        let showGroups = grouped && !groups.isEmpty
        var buckets: [String: Section] = [:]
        for endpoint in snapshot.operationalEndpoints {
            let group = endpoint.serverGroupID.flatMap { groups[$0] }
            if let groupID, (group?.id ?? "") != groupID { continue }
            scopeCount += 1
            let server = ServerRow(
                endpoint: endpoint, group: group, gpus: snapshot.gpusByEndpoint[endpoint.id] ?? [],
                leases: snapshot.leasesByEndpoint[endpoint.id] ?? [], externalJobs: endpoint.externalAllocations,
                node: nil, reading: endpoint.resourceNodes.first { $0.id == "self" }, fresh: fresh
            )
            let matchesServer = query.isEmpty || [
                endpoint.id, endpoint.connectionAddress, endpoint.displayName, endpoint.sshCommand,
                endpoint.workspacePath, group?.displayName
            ].contains { $0?.localizedStandardContains(query) == true }
            var visible: [ServerRow] = []
            var filters = Set<EndpointFilter>()
            for candidate in server.expandedRows() where matchesServer || candidate.matches(query) {
                let matches = candidate.filters
                filters.formUnion(matches)
                if matches.contains(filter) { visible.append(candidate) }
            }
            for item in filters { counts[item, default: 0] += 1 }
            guard !visible.isEmpty else { continue }
            endpoints.append(endpoint)
            // Removal always targets the server behind the matching nodes.
            let key = showGroups ? group?.id ?? "" : ""
            buckets[key, default: Section(group: showGroups ? group : nil, showsHeader: showGroups)]
                .endpoints.append(endpoint)
            buckets[key]?.rows.append(contentsOf: selecting ? [server] : visible)
        }

        sections = buckets.values.sorted { left, right in
            guard let lhs = left.group else { return false }
            guard let rhs = right.group else { return true }
            return lhs.displayName.localizedStandardCompare(rhs.displayName) == .orderedAscending
        }
        // Sort on the displayed values once per row, without constructing
        // SwiftUI views in the comparison function.
        for index in sections.indices {
            let keyed = sections[index].rows.map { (row: $0, key: $0.sortValue(for: sort), address: $0.address) }
            sections[index].rows = keyed.sorted {
                ResourceTableOrder.precedes(
                    $0.key, $1.key, leftAddress: $0.address, rightAddress: $1.address,
                    ascending: direction == .ascending
                )
            }.map(\.row)
        }
    }
}

/// Direct servers and scheduler nodes use the same columns and the same
/// readings for sorting and display. Only a direct server can offer a card
/// from its local inventory.
struct ServerRow: Identifiable {
    let endpoint: EndpointRecord
    let group: ServerGroupRecord?
    let gpus: [GPURecord]
    let leases: [LeaseRecord]
    let externalJobs: [ExternalAllocationRecord]
    let node: SchedulerNodeRecord?
    let reading: ResourceNodeRecord?
    let fresh: Bool

    /// A lease may touch more than one node or list that node more than once.
    /// Index locations once per scheduler before filtering or sorting any rows.
    func expandedRows() -> [Self] {
        guard !endpoint.nodes.isEmpty else { return [self] }
        let readings = Dictionary(endpoint.resourceNodes.map { ($0.id, $0) }, uniquingKeysWith: { first, _ in first })
        let cards = Dictionary(grouping: gpus, by: \.nodeID)
        var tasks: [String: [LeaseRecord]] = [:]
        for lease in leases {
            let local = lease.allocations.filter { $0.endpointID == endpoint.id }
            for name in Set(local.flatMap(\.locations).map(\.node)) { tasks[name, default: []].append(lease) }
        }
        var jobs: [String: [ExternalAllocationRecord]] = [:]
        for job in externalJobs {
            for name in Set(job.locations.map(\.node)) { jobs[name, default: []].append(job) }
        }
        return endpoint.nodes.map { node in
            Self(endpoint: endpoint, group: group, gpus: cards[node.name] ?? [], leases: tasks[node.name] ?? [],
                 externalJobs: jobs[node.name] ?? [], node: node, reading: readings[node.name], fresh: fresh)
        }
    }

    var id: String { node.map { "node:\(endpoint.id):\($0.name)" } ?? "endpoint:\(endpoint.id)" }
    var address: String { node.map { "\(endpoint.connectionAddress) / \($0.name)" } ?? endpoint.connectionAddress }
    var online: Bool { fresh && endpoint.monitorStatus == "ONLINE" }
    var delegated: Bool { node != nil || endpoint.schedulerCapacity != nil || group?.allocation == .delegated }
    var nodeObserved: Bool { online && endpoint.schedulerCapacity != nil }
    var current: ResourceNodeRecord? {
        (node == nil ? online : nodeObserved) && reading?.fresh == true ? reading : nil
    }
    var lastUsage: ResourceNodeUsage? { current == nil ? reading?.lastUsage : nil }
    var peakTemperature: Int? { current == nil ? nil : gpus.compactMap(\.temperature).max() }
    var gpuReadingsAreQuiet: Bool {
        node == nil && gpus.contains { $0.state == "KEEPALIVE" }
            && gpus.allSatisfy { ["KEEPALIVE", "AVAILABLE"].contains($0.state) }
    }
    var highPressure: Bool {
        [current?.cpuUtilizationFraction, current?.memoryFraction].contains { ($0 ?? 0) >= ResourceMetric.nearlyFull }
    }

    var free: Int? {
        guard online else { return nil }
        if let node { return nodeObserved && node.schedulable ? node.freeGPUs : nil }
        guard !delegated, !gpus.isEmpty else { return nil }
        return gpus.filter(\.isPubliclyAvailable).count
    }

    private var hasCapacity: Bool {
        guard delegated else { return online && gpus.contains(where: \.isPubliclyAvailable) }
        guard online, (endpoint.schedulerCapacity?.freeGPUCount ?? 0) > 0 else { return false }
        return node == nil || (free ?? 0) > 0
    }

    var filters: Set<EndpointFilter> {
        var result: Set<EndpointFilter> = [.all]
        if endpointNeedsAttention(endpoint) { result.insert(.connectionFailed) }
        if endpoint.keepalive.isActive || endpoint.keepalive.isTransitioning { result.insert(.keepalive) }
        if hasCapacity { result.insert(.available) }
        if (node?.allocatedGPUs ?? 0) > 0 || gpus.contains(where: { $0.isTaskOccupancy || $0.state == "CONFLICT" }) {
            result.insert(.taskOccupied)
        }
        return result
    }

    func matches(_ query: String) -> Bool {
        let gpuName = node?.gpuName ?? endpoint.schedulerCapacity?.gpuName
        if node?.name.localizedStandardContains(query) == true || gpuName?.localizedStandardContains(query) == true {
            return true
        }
        return gpus.contains { $0.name.localizedStandardContains(query) || $0.taskReference?.localizedStandardContains(query) == true }
            || leases.contains { lease in
                [lease.projectID, lease.taskReference, lease.purpose, lease.holderLabel]
                    .contains { $0?.localizedStandardContains(query) == true }
            }
            || externalJobs.contains { $0.reference.localizedStandardContains(query) }
    }

    var model: String {
        if let node { return "\((node.gpuName ?? endpoint.schedulerCapacity?.gpuName).map(shortGPUModel) ?? "GPU") × \(node.totalGPUs)" }
        if delegated { return endpoint.schedulerCapacity.map { shortGPUModel($0.gpuName) } ?? "—" }
        if !gpus.isEmpty { return "\(shortGPUModel(endpointGPUModelSummary(gpus))) × \(gpus.count)" }
        return hostFacts.isEmpty ? "—" : hostFacts.joined(separator: " · ")
    }

    var hostFacts: [String] {
        var parts: [String] = []
        if let cores = endpoint.cpuCores {
            parts.append(scopedFact(ResourceText.cores(cores), note: endpoint.cpuScopeNote))
        }
        if let total = endpoint.memoryTotalMiB, total > 0 {
            parts.append(scopedFact("\(ResourceText.memory(total)) 内存", note: endpoint.memoryScopeNote))
        }
        return parts
    }

    var assignment: (title: String, detail: String?) {
        if let main = leases.first(where: { $0.runtimeState == "RUNNING" && $0.queueServerID == nil })
            ?? leases.first(where: { $0.queueServerID == nil }) {
            let extras = leases.filter { $0.queueServerID == nil }.count - 1
            let name = main.taskReference ?? main.purpose ?? "未命名任务"
            return (extras > 0 ? "\(name) · 另 \(extras) 项" : name, "\(main.holderLabel) · \(main.projectID)")
        }
        if leases.contains(where: { $0.queueServerID != nil }) { return ("排队作业预留", nil) }
        if delegated {
            if !externalJobs.isEmpty { return ("外部作业", externalJobs.map(\.reference).joined(separator: "、")) }
            return ("—", nil)
        }
        guard fresh else { return ("任务未确认", "显示上次数据") }
        let keeper = endpoint.keepalive
        if online && keeper.hasError { return ("占卡异常", keeper.message ?? "\(max(keeper.errorGPUCount, 1)) 张 GPU 占卡失败") }
        if gpus.contains(where: { ["BUSY_UNMANAGED", "CONFLICT", "ORPHANED_BUSY"].contains($0.state) }) {
            return ("外部进程", nil)
        }
        if keeper.isActive { return ("占卡中", "\(keeper.activeGPUCount) 张 GPU") }
        if keeper.isTransitioning { return ("正在切换占卡", nil) }
        if keeper.isInCooldown { return ("占卡冷却中", "约 \(keeper.cooldownMinutes) 分钟后自动占卡") }
        return ("—", nil)
    }

    var assignmentHelp: String {
        var lines = leases.map { lease in
            if lease.queueServerID != nil { return "排队作业预留 · \(lease.gpuCount) GPU" }
            return "\(lease.projectID) · \(lease.taskReference ?? lease.purpose ?? "未命名任务") · \(lease.gpuCount) GPU"
        }
        if !externalJobs.isEmpty { lines.append("外部作业 · " + externalJobs.map(\.reference).joined(separator: "、")) }
        if online && endpoint.keepalive.hasError { lines.append("占卡异常 · \(endpoint.keepalive.message ?? "请查看服务器详情")") }
        if lines.isEmpty {
            let task = assignment
            return [task.title, task.detail].compactMap { $0 }.joined(separator: " · ")
        }
        return lines.joined(separator: "\n")
    }

    func sortValue(for field: EndpointSort) -> ResourceTableSortValue? {
        switch field {
        case .id: return .text(address)
        case .assignment, .gpuModel:
            let text = field == .assignment ? assignment.title : model
            return text == "—" ? nil : .text(text)
        case .availableGPU: return free.map { .number(Double($0)) }
        case .gpuUtilization: return current?.gpuUtilizationFraction.map(ResourceTableSortValue.number)
        case .gpuMemory: return current?.gpuMemoryFraction.map(ResourceTableSortValue.number)
        case .cpuLoad: return current?.cpuUtilizationFraction.map(ResourceTableSortValue.number)
        case .memory: return current?.memoryFraction.map(ResourceTableSortValue.number)
        case .temperature: return peakTemperature.map { .number(Double($0)) }
        case .attention:
            let rank = (endpointNeedsAttention(endpoint) ? 3 : 0)
                + (gpus.contains(where: gpuNeedsAttention) || node?.schedulable == false ? 2 : 0)
                + (highPressure ? 1 : 0)
            return .number(Double(rank))
        }
    }
}

/// Reserve the same gutter beside the header and the scrolling rows.
struct TableScrollStyle: NSViewRepresentable {
    var hideWhenUnused = false

    func makeNSView(context: Context) -> TableScrollAnchor { TableScrollAnchor() }
    func updateNSView(_ view: TableScrollAnchor, context: Context) {
        view.hideWhenUnused = hideWhenUnused
        view.applyStyle()
    }
}

final class TableScrollAnchor: NSView {
    var hideWhenUnused = false

    override func viewDidMoveToWindow() {
        super.viewDidMoveToWindow()
        applyStyle()
    }

    func applyStyle() {
        DispatchQueue.main.async { [weak self] in
            guard let scroll = self?.enclosingScrollView else { return }
            scroll.scrollerStyle = .legacy
            scroll.autohidesScrollers = self?.hideWhenUnused ?? false
        }
    }
}
