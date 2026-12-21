import AppKit
import SwiftUI

enum EndpointFilter: String, CaseIterable, Identifiable {
    case all
    case available
    case taskOccupied
    case keepalive
    case connectionFailed

    var id: String { rawValue }

    var label: String {
        switch self {
        case .all: return "全部"
        case .available: return "有空闲"
        case .taskOccupied: return "使用中"
        case .keepalive: return "占卡中"
        case .connectionFailed: return "连接异常"
        }
    }
}


enum EndpointSort: String, CaseIterable, Identifiable {
    case attention
    case id
    case assignment
    case availableGPU
    case gpuModel
    case gpuUtilization
    case gpuMemory
    case cpuLoad
    case memory
    case temperature

    var id: String { rawValue }

    var label: String {
        switch self {
        case .attention: return "需要留意"
        case .id: return "服务器"
        case .assignment: return "任务"
        case .availableGPU: return "空闲"
        case .gpuModel: return "每张卡"
        case .gpuUtilization: return "GPU"
        case .gpuMemory: return "显存"
        case .cpuLoad: return "CPU"
        case .memory: return "内存"
        case .temperature: return "温度"
        }
    }

    var systemImage: String {
        switch self {
        case .attention: return "exclamationmark.circle"
        case .id: return "server.rack"
        case .assignment: return "list.bullet.rectangle"
        case .availableGPU: return "checkmark.circle"
        case .gpuModel: return "square.grid.3x2"
        case .gpuUtilization: return "cube"
        case .gpuMemory: return "square.stack.3d.up"
        case .cpuLoad: return "cpu"
        case .memory: return "memorychip"
        case .temperature: return "thermometer.medium"
        }
    }

    var defaultDirection: EndpointSortDirection {
        switch self {
        case .id, .assignment, .gpuModel: return .ascending
        default: return .descending
        }
    }
}


/// A column a person can hide.  The server, its count of free cards and the row
/// itself always stay, because those are what the table is for.
enum EndpointColumn: String, CaseIterable, Identifiable {
    case assignment
    case cards
    case gpuUtilization
    case gpuMemory
    case cpu
    case memory
    case temperature

    var id: String { rawValue }

    var label: String {
        switch self {
        case .assignment: "任务"
        case .cards: "每张卡"
        case .gpuUtilization: "GPU"
        case .gpuMemory: "显存"
        case .cpu: "CPU"
        case .memory: "内存"
        case .temperature: "GPU 温度"
        }
    }
}


enum EndpointSortDirection: Equatable {
    case ascending
    case descending
}


struct ResourcesDashboard: View {
    @ObservedObject var store: BrokerStore
    /// nil is every server; "" is the servers outside any group.
    let groupID: String?
    @State private var filter: EndpointFilter = .all
    @State private var searchText = ""
    @State private var sort: EndpointSort = .id
    @State private var sortDirection: EndpointSortDirection = .ascending
    @State private var isSelectingForRemoval = false
    @State private var selectedEndpointIDs: Set<String> = []
    @State private var isRemovingEndpoints = false
    @State private var showsViewPanel = false
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Namespace private var filterSelection
    @AppStorage("serverTableHiddenColumns") private var hiddenColumnsRaw = EndpointColumn.temperature.rawValue
    @AppStorage("serverTableGrouped") private var groupsTable = true
    let manageGroups: () -> Void
    let openEndpoint: (EndpointRecord) -> Void

    private var endpoints: [EndpointRecord] { store.snapshot.operationalEndpoints }

    private var visibleColumns: Set<EndpointColumn> {
        let hidden = Set(hiddenColumnsRaw.split(separator: ",").map(String.init))
        return Set(EndpointColumn.allCases.filter { !hidden.contains($0.rawValue) })
    }

    private func setColumn(_ column: EndpointColumn, visible: Bool) {
        var columns = visibleColumns
        if visible { columns.insert(column) } else { columns.remove(column) }
        hiddenColumnsRaw = EndpointColumn.allCases
            .filter { !columns.contains($0) }
            .map(\.rawValue)
            .joined(separator: ",")
    }

    /// Selected endpoints still in the snapshot, so a server removed
    /// elsewhere drops out of the selection on the next refresh.
    private var selectedEndpoints: [EndpointRecord] {
        endpoints.filter { selectedEndpointIDs.contains($0.id) }
    }

    var body: some View {
        let table = ServerTable(
            snapshot: store.snapshot, fresh: store.freshness == .fresh, groupID: groupID,
            grouped: groupsTable, selecting: isSelectingForRemoval, search: searchText,
            filter: filter, sort: sort, direction: sortDirection
        )
        VStack(alignment: .leading, spacing: 10) {
            controlBar(table)
            if !store.snapshot.pendingAllocations.isEmpty {
                pendingRequests(in: table)
            }
            if isSelectingForRemoval {
                removalSelectionBar(table.endpoints)
            }
            if table.endpoints.isEmpty {
                emptyTable(table)
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                endpointTable(table)
            }
        }
        .padding(.horizontal, 24)
        .padding(.top, 16)
        .padding(.bottom, 12)
        .onChange(of: sort) { _, newSort in
            sortDirection = newSort.defaultDirection
        }
    }

    @ViewBuilder
    private func pendingRequests(in table: ServerTable) -> some View {
        let ids = Set(table.endpoints.map(\.id))
        let requests = store.snapshot.pendingAllocations.filter { ids.contains($0.endpointID) }
        if let first = requests.first {
            HStack {
                Image(systemName: "clock").foregroundStyle(DesignTokens.warning)
                if requests.count == 1 {
                    Text("\(first.taskReference ?? "任务") · \(first.stateLabel)").lineLimit(1)
                    Spacer()
                    if let endpoint = store.snapshot.endpoint(id: first.endpointID) {
                        Button("查看申请") { openEndpoint(endpoint) }.buttonStyle(.link)
                    }
                } else {
                    Menu("\(requests.count) 个分配待确认") {
                        ForEach(requests) { request in
                            if let endpoint = store.snapshot.endpoint(id: request.endpointID) {
                                Button("\(request.taskReference ?? "任务") · \(endpoint.connectionAddress) · \(request.stateLabel)") {
                                    openEndpoint(endpoint)
                                }
                            }
                        }
                    }
                    .fixedSize()
                    Spacer()
                }
            }
            .font(Typography.annotation)
        }
    }

    private func controlBar(_ table: ServerTable) -> some View {
        HStack(spacing: 8) {
            HStack(spacing: 0) {
                ForEach(EndpointFilter.allCases) { item in
                    FilterChip(
                        label: item.label,
                        count: table.counts[item, default: 0],
                        selected: filter == item,
                        selection: filterSelection
                    ) { filter = item }
                }
            }
            .padding(3)
            .background(
                DesignTokens.ink.opacity(DesignTokens.Alpha.hairline),
                in: RoundedRectangle(cornerRadius: DesignTokens.Radius.panel - 1, style: .continuous)
            )
            .animation(reduceMotion ? nil : .easeOut(duration: 0.2), value: filter)
            Spacer(minLength: 8)
            HStack(spacing: 6) {
                Image(systemName: "magnifyingglass").accessibilityHidden(true)
                TextField("搜索服务器、GPU、项目或任务", text: $searchText)
                    .textFieldStyle(.plain)
                    .font(Typography.body)
                    .foregroundStyle(DesignTokens.ink)
                    .accessibilityLabel("搜索服务器、GPU、项目或任务")
                if !searchText.isEmpty {
                    Button("清除搜索", systemImage: "xmark.circle.fill") { searchText = "" }
                        .labelStyle(.iconOnly)
                        .buttonStyle(.plain)
                }
            }
            .font(Typography.annotation)
            .foregroundStyle(DesignTokens.mutedInk)
            .padding(.horizontal, 9)
            .frame(minWidth: 120, maxWidth: 260, minHeight: 30, maxHeight: 30)
            .background(DesignTokens.surface, in: RoundedRectangle(cornerRadius: DesignTokens.Radius.control))
            .overlay(RoundedRectangle(cornerRadius: DesignTokens.Radius.control).strokeBorder(DesignTokens.tileStrokeStrong))
            Button { showsViewPanel.toggle() } label: {
                Label("视图", systemImage: "slider.horizontal.3")
            }
            .buttonStyle(SecondaryActionButtonStyle())
            .help("显示列、排序和分组")
            .accessibilityIdentifier("server-table-view")
            .popover(isPresented: $showsViewPanel, arrowEdge: .bottom) { viewPanel }
        }
    }

    /// Everything that changes how the table reads, out of the way until asked for.
    private var viewPanel: some View {
        HStack(alignment: .top, spacing: 0) {
            viewPanelSection("显示列") {
                ForEach(EndpointColumn.allCases) { column in
                    Toggle(column.label, isOn: Binding(
                        get: { visibleColumns.contains(column) },
                        set: { setColumn(column, visible: $0) }
                    ))
                    .toggleStyle(.checkbox)
                }
            }
            Divider()
            viewPanelSection("排序") {
                Picker("排序", selection: $sort) {
                    ForEach(EndpointSort.allCases) { item in
                        Text(item.label).tag(item)
                    }
                }
                .pickerStyle(.radioGroup)
                .labelsHidden()
                Picker("顺序", selection: $sortDirection) {
                    Text("升序").tag(EndpointSortDirection.ascending)
                    Text("降序").tag(EndpointSortDirection.descending)
                }
                .pickerStyle(.segmented)
                .labelsHidden()
            }
            Divider()
            viewPanelSection("分组") {
                Picker("分组", selection: $groupsTable) {
                    Text("按服务器组").tag(true)
                    Text("不分组").tag(false)
                }
                .pickerStyle(.radioGroup)
                .labelsHidden()
                Divider().padding(.vertical, 6)
                Button("管理服务器组…") {
                    showsViewPanel = false
                    manageGroups()
                }
                .buttonStyle(.link)
                .accessibilityIdentifier("manage-server-groups")
                if store.supportsEndpointDelete {
                    Button("批量移除服务器…") {
                        showsViewPanel = false
                        toggleRemovalSelection()
                    }
                    .buttonStyle(.link)
                    .help("勾选多台服务器，一次从 ServerPilot 移除")
                    .accessibilityIdentifier("endpoint-bulk-remove-mode")
                }
            }
        }
        .font(Typography.body)
        .fixedSize()
    }

    private func viewPanelSection<Content: View>(
        _ title: String,
        @ViewBuilder content: () -> Content
    ) -> some View {
        VStack(alignment: .leading, spacing: 7) {
            Text(title)
                .font(Typography.annotation.weight(.semibold))
                .foregroundStyle(DesignTokens.mutedInk)
                .accessibilityAddTraits(.isHeader)
            content()
        }
        .padding(14)
    }

    @ViewBuilder
    private func emptyTable(_ table: ServerTable) -> some View {
        if endpoints.isEmpty && store.freshness == .waiting {
            ProgressView("正在连接本机服务").frame(maxWidth: .infinity, maxHeight: .infinity)
        } else if endpoints.isEmpty && store.freshness != .fresh {
            ContentUnavailableView("无法读取服务器列表", systemImage: "wifi.exclamationmark")
        } else if endpoints.isEmpty {
            ContentUnavailableView("暂无服务器", systemImage: "server.rack",
                                   description: Text("点击右上角的「添加服务器」开始监控。"))
        } else if table.scopeCount == 0 {
            ContentUnavailableView {
                Label("这个组还没有服务器", systemImage: "rectangle.3.group")
            } actions: {
                Button("管理服务器组", action: manageGroups)
            }
        } else {
            ContentUnavailableView {
                Label(filter == .available && store.freshness != .fresh ? "暂时无法确认空闲资源" : "没有匹配的服务器",
                      systemImage: "magnifyingglass")
            } actions: {
                Button("清除筛选和搜索") {
                    filter = .all
                    searchText = ""
                }
            }
        }
    }

    private func endpointTable(_ table: ServerTable) -> some View {
        GeometryReader { proxy in
            // Columns fold from the right as the window narrows, counting only
            // the ones a person chose to show.
            let columns = visibleColumns
            let tier = EndpointTableLayout.tier(
                width: proxy.size.width - EndpointTableLayout.scrollbarWidth,
                columns: columns
            )
            let plan = EndpointTableLayout.Plan(
                width: proxy.size.width - EndpointTableLayout.scrollbarWidth,
                tier: tier,
                columns: columns,
                addresses: table.sections.flatMap { $0.rows.map(\.address) }
            )
            VStack(alignment: .leading, spacing: 0) {
                EndpointTableHeader(
                    tier: tier,
                    columns: columns,
                    sort: sort,
                    direction: sortDirection,
                    averageWindowSeconds: table.sections.lazy.flatMap(\.rows).compactMap { $0.current?.averageWindowSeconds }.first,
                    selectSort: selectSort
                )
                .padding(.trailing, EndpointTableLayout.scrollbarWidth)
                ScrollView {
                    LazyVStack(spacing: EndpointTableLayout.groupSpacing) {
                        ForEach(table.sections) { section in
                            groupCard(section, tier: tier, columns: columns)
                        }
                    }
                    .frame(width: proxy.size.width - EndpointTableLayout.scrollbarWidth, alignment: .leading)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .id("\(sort.rawValue)-\(sortDirection == .ascending)-\(filter.rawValue)")
                    .background(TableScrollStyle(hideWhenUnused: true))
                }
                tableFooter(table, showsLegend: tier.showsGPUModel && columns.contains(.cards))
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
            .environment(\.endpointColumnPlan, plan)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
        // Labelling this container turned it into one leaf element and hid
        // every row inside it.
        .accessibilityElement(children: .contain)
    }

    /// A group is its own card, so the page plane between two cards is the
    /// boundary; the columns above still line up with every row in every card.
    private func groupCard(
        _ section: ServerTable.Section,
        tier: EndpointTableLayout.Tier,
        columns: Set<EndpointColumn>
    ) -> some View {
        let shape = RoundedRectangle(cornerRadius: DesignTokens.Radius.panel, style: .continuous)
        return LazyVStack(spacing: 0) {
            if section.showsHeader {
                EndpointGroupSectionHeader(
                    title: section.group?.displayName ?? "未分组的服务器",
                    summary: endpointGroupCapacitySummary(section.endpoints, group: section.group, store: store),
                    actionTitle: section.group == nil ? "管理服务器组" : nil,
                    action: section.group == nil ? manageGroups : nil,
                    connections: section.endpoints.filter { $0.connection.supported },
                    setConnection: { store.setConnection($0, enabled: $1) }
                )
            }
            ForEach(section.rows) { row in
                EndpointTableRow(
                    row: row, store: store, tier: tier, columns: columns,
                    removalMark: isSelectingForRemoval ? selectedEndpointIDs.contains(row.endpoint.id) : nil
                ) {
                    if isSelectingForRemoval { toggleSelection(row.endpoint) }
                    else { openEndpoint(row.endpoint) }
                }
                .overlay(alignment: .top) {
                    if section.showsHeader || row.id != section.rows.first?.id { EndpointTableDivider() }
                }
            }
        }
        .background(shape.fill(DesignTokens.surface))
        // Increase Contrast asks for a drawn boundary; `tileStroke` is fully
        // transparent otherwise.
        .overlay(shape.strokeBorder(DesignTokens.tileStroke, lineWidth: 1))
        .clipShape(shape)
    }

    /// The totals sit where a Mac app keeps them, at the foot of the window's
    /// content, rather than taking a band above the table.
    private func tableFooter(_ table: ServerTable, showsLegend: Bool) -> some View {
        let rows = table.sections.lazy.flatMap(\.rows)
        let direct = rows.filter { !$0.delegated }
        let online = direct.filter(\.online)
        let gpus = online.flatMap(\.gpus)
        let free = online.compactMap(\.free).reduce(0, +)
        let models = Dictionary(grouping: gpus, by: \.name)
        let summary = models.keys.sorted().map { "\(shortGPUModel($0)) × \(models[$0]?.count ?? 0)" }.joined(separator: " · ")
        let delegated = table.endpoints.count - direct.count
        return HStack(spacing: 14) {
            Text("\(table.endpoints.count) 台服务器")
            if store.freshness != .fresh {
                Text("本机未更新").foregroundStyle(DesignTokens.danger)
            } else if !gpus.isEmpty {
                Text("\(free)/\(gpus.count) 张空闲").help("仅统计当前结果中在线的直连服务器")
            } else if online.isEmpty && !direct.isEmpty {
                Text("直连服务器均未在线")
            }
            if delegated > 0 { Text("\(delegated) 台按需申请") }
            if !summary.isEmpty {
                Text(summary).lineLimit(1).truncationMode(.tail).layoutPriority(-1).help(summary)
            }
            Spacer(minLength: 8)
            if showsLegend && rows.contains(where: { !$0.gpus.isEmpty || $0.node != nil }) { CardLegend() }
        }
        .lineLimit(1)
        .font(Typography.annotation)
        .monospacedDigit()
        .foregroundStyle(DesignTokens.mutedInk)
        .padding(.horizontal, EndpointTableLayout.cardPadding)
        .frame(height: 30)
    }

    private func removalSelectionBar(_ filteredEndpoints: [EndpointRecord]) -> some View {
        let selected = selectedEndpoints
        let selectedVisible = filteredEndpoints.filter { selectedEndpointIDs.contains($0.id) }.count
        let allFilteredSelected = !filteredEndpoints.isEmpty && selectedVisible == filteredEndpoints.count
        return HStack(spacing: 12) {
            Text("已选 \(selected.count) 台")
                .font(Typography.label)
                .foregroundStyle(DesignTokens.ink)
                .monospacedDigit()
            Button(allFilteredSelected ? "取消全选" : "全选当前结果（\(filteredEndpoints.count) 台）") {
                if allFilteredSelected {
                    selectedEndpointIDs.subtract(filteredEndpoints.map(\.id))
                } else {
                    selectedEndpointIDs.formUnion(filteredEndpoints.map(\.id))
                }
            }
            .buttonStyle(.borderless)
            .disabled(filteredEndpoints.isEmpty)
            .accessibilityIdentifier("endpoint-bulk-select-all")
            if selectedVisible < selected.count {
                Text("其中 \(selected.count - selectedVisible) 台不在当前结果中")
                    .font(Typography.annotation)
                    .foregroundStyle(DesignTokens.warning)
                    .lineLimit(1)
            }
            Spacer(minLength: 0)
            Button(selected.isEmpty ? "移除…" : "移除 \(selected.count) 台…", action: removeSelectedEndpoints)
                .buttonStyle(SoftButtonStyle(tint: DesignTokens.danger, foreground: DesignTokens.onInteraction))
                .disabled(selected.isEmpty || isRemovingEndpoints || !store.allowsEndpointLifecycleMutations)
                .help(store.allowsEndpointLifecycleMutations
                    ? "从本机控制面移除所选服务器；不会停止远端进程"
                    : store.endpointLifecycleMutationUnavailableReason)
                .accessibilityIdentifier("endpoint-bulk-remove-action")
            Button("完成", action: toggleRemovalSelection)
                .buttonStyle(.borderless)
                .accessibilityLabel("完成批量移除")
        }
    }

    private func toggleRemovalSelection() {
        isSelectingForRemoval.toggle()
        selectedEndpointIDs = []
    }

    private func toggleSelection(_ endpoint: EndpointRecord) {
        if selectedEndpointIDs.contains(endpoint.id) {
            selectedEndpointIDs.remove(endpoint.id)
        } else {
            selectedEndpointIDs.insert(endpoint.id)
        }
    }

    private func removeSelectedEndpoints() {
        let targets = selectedEndpoints
        guard !targets.isEmpty, confirmEndpointsDelete(targets) else { return }
        isRemovingEndpoints = true
        store.deleteEndpoints(targets) { result in
            isRemovingEndpoints = false
            selectedEndpointIDs.subtract(result.removedIDs)
            if result.failures.isEmpty {
                isSelectingForRemoval = false
            }
        }
    }

    private func selectSort(_ newSort: EndpointSort) {
        if sort == newSort {
            sortDirection = sortDirection == .ascending ? .descending : .ascending
        } else {
            sortDirection = newSort.defaultDirection
            sort = newSort
        }
    }

}


/// One segment of the filter above the table.  The white block marks the one in
/// use without spending a colour on it, and the count is already the answer.
struct FilterChip: View {
    let label: String
    let count: Int
    let selected: Bool
    let selection: Namespace.ID
    var unit = "台"
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            HStack(spacing: 5) {
                Text(label)
                    .font(selected ? Typography.rowPrimary : Typography.body)
                    .foregroundStyle(selected ? DesignTokens.ink : DesignTokens.mutedInk)
                Text("\(count)")
                    .font(Typography.annotation)
                    .monospacedDigit()
                    .foregroundStyle(DesignTokens.mutedInk)
            }
            .padding(.horizontal, 10)
            .frame(height: 24)
            .background {
                if selected {
                    RoundedRectangle(cornerRadius: DesignTokens.Radius.control, style: .continuous)
                        .fill(DesignTokens.surface)
                        .shadow(color: .black.opacity(DesignTokens.Alpha.fill), radius: 1.5, y: 0.5)
                        .matchedGeometryEffect(id: "selection", in: selection)
                }
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .fixedSize()
        .accessibilityLabel(label)
        .accessibilityValue("\(count) \(unit)\(selected ? "，已选中" : "")")
    }
}

/// Column geometry for the server table, in three folding tiers.
///
/// A grid would buy width by giving up the one thing this page is for, comparing
/// machines down a column, so width is solved here instead: the address lane keeps
/// a hard floor at every viewport, and the two columns whose facts are also in the
/// row tooltip and the detail sheet fold away beneath it.  No tier drops a metric;
/// only a person does, from the view panel.

enum EndpointTableLayout {
    static let scrollbarWidth = NSScroller.scrollerWidth(for: .regular, scrollerStyle: .legacy)
    /// host:port at 13 pt, and the status word beneath it, before the
    /// addresses on screen are measured.
    static let addressLane: CGFloat = 200
    /// The server column hugs the longest address on screen within this range.
    static let addressRange: ClosedRange<CGFloat> = 150...280
    /// A bar longer than this reads no better; past it the room goes to 任务.
    static let pressureMax: CGFloat = 150
    static let cardPadding: CGFloat = 16
    /// Two lines of text; the room around them is the point.
    static let rowHeight: CGFloat = 56
    static let headerHeight: CGFloat = 40
    /// The sorted column's pill reaches this far past its text, so the text
    /// stays over the column it names.
    static let headerPillInset: CGFloat = 5
    static let groupSpacing: CGFloat = 12
    /// The figure beside a bar, wide enough for "100%".
    static let meterFigureWidth: CGFloat = 34
    static let meterHeight: CGFloat = 8

    enum Tier {
        /// Every column.
        case wide
        /// Without 每张卡.
        case medium
        /// Without 每张卡 and 任务.
        case compact

        var showsGPUModel: Bool { self == .wide }
        var showsAssignment: Bool { self != .compact }

        var columnSpacing: CGFloat { self == .wide ? 12 : 10 }
        var assignmentWidth: CGFloat { self == .wide ? 164 : 150 }
        /// Eight squares of 11 pt, and a model such as `A800-SXM4-80GB × 8` under them.
        var gpuModelWidth: CGFloat { 128 }
        var availabilityWidth: CGFloat { 60 }
        var temperatureWidth: CGFloat { 60 }

        /// A percentage beside its bar.  The bar never disappears: a number that
        /// cannot be compared down a column is the defect this table exists to
        /// fix, and metrics drawn two ways read as two classes of fact.
        var pressureWidth: CGFloat { self == .compact ? 76 : 80 }

        /// Content width this tier needs before the address lane would be squeezed.
        func minimumWidth(columns: Set<EndpointColumn>) -> CGFloat {
            var widths = [EndpointTableLayout.addressLane, availabilityWidth]
            if showsAssignment, columns.contains(.assignment) { widths.append(assignmentWidth) }
            if showsGPUModel, columns.contains(.cards) { widths.append(gpuModelWidth) }
            for metric in [EndpointColumn.gpuUtilization, .gpuMemory, .cpu, .memory] where columns.contains(metric) {
                widths.append(pressureWidth)
            }
            if columns.contains(.temperature) { widths.append(temperatureWidth) }
            return widths.reduce(0, +) + columnSpacing * CGFloat(widths.count - 1)
        }
    }

    /// How wide each column is, decided once per layout and read by the header
    /// and every row through the environment, so they cannot disagree.
    ///
    /// The server column hugs the addresses on screen; what the fixed columns
    /// leave is shared between the bars, which lengthen up to `pressureMax`,
    /// and 任务, which takes the rest.  Handing it all to one column left a
    /// field of blank between two others, whichever column that was.
    struct Plan: Equatable {
        var address: CGFloat
        var assignment: CGFloat
        var pressure: CGFloat
        /// Without 任务 the server column takes the row.
        var addressFills: Bool

        static let minimum = Plan(
            address: EndpointTableLayout.addressLane,
            assignment: Tier.wide.assignmentWidth,
            pressure: Tier.wide.pressureWidth,
            addressFills: false
        )

        init(address: CGFloat, assignment: CGFloat, pressure: CGFloat, addressFills: Bool) {
            self.address = address
            self.assignment = assignment
            self.pressure = pressure
            self.addressFills = addressFills
        }

        init(width: CGFloat, tier: Tier, columns: Set<EndpointColumn>, addresses: [String]) {
            let range = EndpointTableLayout.addressRange
            // Room for the unset-workspace triangle beside the widest address.
            let spare = width - 2 * EndpointTableLayout.cardPadding - tier.minimumWidth(columns: columns)
            let limit = min(range.upperBound, EndpointTableLayout.addressLane + spare)
            address = max(range.lowerBound, min(EndpointTableLayout.widestAddress(addresses) + 24, limit))
            let showsAssignment = tier.showsAssignment && columns.contains(.assignment)
            let meters = CGFloat([EndpointColumn.gpuUtilization, .gpuMemory, .cpu, .memory].filter(columns.contains).count)
            var fixed = address + tier.availabilityWidth
            var count = 2 + meters + (showsAssignment ? 1 : 0)
            if tier.showsGPUModel, columns.contains(.cards) {
                fixed += tier.gpuModelWidth
                count += 1
            }
            if columns.contains(.temperature) {
                fixed += tier.temperatureWidth
                count += 1
            }
            let flexible = width - EndpointTableLayout.cardPadding * 2 - fixed - tier.columnSpacing * (count - 1)
            let extra = max(0, flexible - (showsAssignment ? tier.assignmentWidth : 0) - meters * tier.pressureWidth)
            let barShare = meters > 0
                ? min(EndpointTableLayout.pressureMax - tier.pressureWidth, extra * (showsAssignment ? 0.5 : 1) / meters)
                : 0
            pressure = tier.pressureWidth + barShare
            assignment = showsAssignment ? tier.assignmentWidth + extra - barShare * meters : 0
            addressFills = !showsAssignment
        }
    }

    /// The widest host:port as the table sets it, in `Typography.rowPrimary`.
    static func widestAddress(_ addresses: [String]) -> CGFloat {
        let font = NSFont.monospacedDigitSystemFont(ofSize: NSFont.systemFontSize, weight: .medium)
        return addresses.map { ($0 as NSString).size(withAttributes: [.font: font]).width }.max() ?? 0
    }

    static func tier(width: CGFloat, columns: Set<EndpointColumn>) -> Tier {
        let content = width - cardPadding * 2
        if content >= Tier.wide.minimumWidth(columns: columns) { return .wide }
        if content >= Tier.medium.minimumWidth(columns: columns) { return .medium }
        return .compact
    }
}

private struct EndpointColumnPlanKey: EnvironmentKey {
    static let defaultValue = EndpointTableLayout.Plan.minimum
}

extension EnvironmentValues {
    var endpointColumnPlan: EndpointTableLayout.Plan {
        get { self[EndpointColumnPlanKey.self] }
        set { self[EndpointColumnPlanKey.self] = newValue }
    }
}

/// Hairline between two rows of the table; omitted before the first row.

private struct EndpointTableDivider: View {
    var body: some View {
        Rectangle()
            .fill(DesignTokens.surfaceStroke)
            .frame(height: 1)
    }
}


/// A band that cuts the server table by group without turning rows into cards.

private struct EndpointGroupSectionHeader: View {
    let title: String
    let summary: String
    var actionTitle: String? = nil
    var action: (() -> Void)? = nil

    let connections: [EndpointRecord]
    let setConnection: (EndpointRecord, Bool) -> Void

    var body: some View {
        HStack(spacing: 8) {
            Text(title)
                .font(Typography.label)
                .foregroundStyle(DesignTokens.ink)
                .lineLimit(1)
            Spacer(minLength: 8)
            Text(summary)
                .font(Typography.annotation)
                .monospacedDigit()
                .foregroundStyle(DesignTokens.mutedInk)
                .lineLimit(1)
                .fixedSize()
            ForEach(connections) { endpoint in
                Menu(endpoint.connection.label) {
                    if let message = endpoint.connection.message { Text(message) }
                    Button("连接并自动维持") { setConnection(endpoint, true) }
                    if endpoint.connection.enabled {
                        Button("停止维持并断开连接") { setConnection(endpoint, false) }
                    }
                }
                .font(Typography.annotation)
                .fixedSize()
                .accessibilityLabel("\(endpoint.connectionAddress) 连接管理")
            }
            if let actionTitle, let action {
                Button(actionTitle, action: action)
                    .buttonStyle(.borderless)
                    .font(Typography.annotation)
                    .foregroundStyle(DesignTokens.interaction)
                    .fixedSize()
                    .accessibilityLabel(actionTitle)
            }
        }
        .padding(.horizontal, EndpointTableLayout.cardPadding)
        .padding(.vertical, 10)
        .background(DesignTokens.ink.opacity(DesignTokens.Alpha.hairline))
        .accessibilityAddTraits(.isHeader)
        .modifier(EndpointGroupSectionHeaderAccessibility(
            title: title,
            summary: summary,
            combined: action == nil && connections.isEmpty
        ))
        .accessibilityIdentifier(action == nil ? "server-group-header" : "ungrouped-server-header")
    }
}


private struct EndpointGroupSectionHeaderAccessibility: ViewModifier {
    let title: String
    let summary: String
    let combined: Bool

    func body(content: Content) -> some View {
        if combined {
            content
                .accessibilityElement(children: .ignore)
                .accessibilityLabel(title)
                .accessibilityValue(summary)
        } else {
            content.accessibilityElement(children: .contain)
        }
    }
}

/// The table's column headers, which are also its sort controls.

private struct EndpointTableHeader: View {
    let tier: EndpointTableLayout.Tier
    let columns: Set<EndpointColumn>
    let sort: EndpointSort
    let direction: EndpointSortDirection
    /// The window the load columns average over, to say so where they are named.
    let averageWindowSeconds: Int?
    let selectSort: (EndpointSort) -> Void
    @Environment(\.endpointColumnPlan) private var plan

    var body: some View {
        HStack(spacing: tier.columnSpacing) {
            header(.id, centered: false)
                .frame(minWidth: plan.address, maxWidth: plan.addressFills ? .infinity : plan.address, alignment: .leading)
            if tier.showsAssignment, columns.contains(.assignment) {
                header(.assignment, centered: false)
                    .frame(minWidth: plan.assignment, maxWidth: .infinity, alignment: .leading)
            }
            if tier.showsGPUModel, columns.contains(.cards) {
                header(.gpuModel, centered: true)
                    .frame(width: tier.gpuModelWidth)
            }
            header(.availableGPU, centered: true)
                .frame(width: tier.availabilityWidth)
            if columns.contains(.gpuUtilization) {
                header(.gpuUtilization, centered: true)
                    .frame(width: plan.pressure)
            }
            if columns.contains(.gpuMemory) {
                header(.gpuMemory, centered: true)
                    .frame(width: plan.pressure)
            }
            if columns.contains(.cpu) {
                header(.cpuLoad, centered: true)
                    .frame(width: plan.pressure)
            }
            if columns.contains(.memory) {
                header(.memory, centered: true)
                    .frame(width: plan.pressure)
            }
            if columns.contains(.temperature) {
                header(.temperature, centered: true)
                    .frame(width: tier.temperatureWidth)
            }
        }
        .padding(.horizontal, EndpointTableLayout.cardPadding)
        .frame(height: EndpointTableLayout.headerHeight)
        .background(shape.fill(DesignTokens.surface))
        .overlay(shape.strokeBorder(DesignTokens.tileStroke, lineWidth: 1))
        .padding(.bottom, 8)
    }

    private var shape: some InsettableShape {
        RoundedRectangle(cornerRadius: DesignTokens.Radius.panel, style: .continuous)
    }

    private func helpText(_ key: EndpointSort) -> String {
        if key == .availableGPU { return "按空闲数排序 · 调度节点显示尚未分配的卡，申请时由调度器校验" }
        guard let averageWindowSeconds, [.gpuUtilization, .gpuMemory, .cpuLoad, .memory].contains(key) else {
            return "按\(key.label)排序"
        }
        return "按\(key.label)排序 · 数值为最近 \(averageWindowSeconds) 秒平均"
    }

    private func header(_ key: EndpointSort, centered: Bool) -> some View {
        EndpointColumnHeader(
            key: key,
            centered: centered,
            isSorted: key == sort,
            direction: direction,
            select: { selectSort(key) }
        )
        .help(helpText(key))
        // The headers this table used to have were unnamed to assistive
        // technology; the sort bar that stood in for them carried these names,
        // so they come back attached to the headers themselves.
        .accessibilityLabel("按\(key.label)排序")
        .accessibilityValue(key == sort ? (direction == .ascending ? "升序" : "降序") : "未使用")
    }
}

/// What a column measures, its name, and how it sorts.
private struct EndpointColumnHeader: View {
    let key: EndpointSort
    /// Text columns read from the left; a column of figures, squares or bars
    /// has its name centred over them.
    let centered: Bool
    let isSorted: Bool
    let direction: EndpointSortDirection
    let select: () -> Void
    @State private var hovering = false

    private var arrow: String {
        guard isSorted else { return "arrow.up.arrow.down" }
        return direction == .ascending ? "arrow.up" : "arrow.down"
    }

    var body: some View {
        Button(action: select) {
            HStack(spacing: 4) {
                Image(systemName: key.systemImage)
                Text(key.label)
                    .lineLimit(1)
                Image(systemName: arrow)
                    .imageScale(.small)
                    .opacity(isSorted || hovering ? 1 : 0.55)
            }
            .font(Typography.annotation)
            .foregroundStyle(isSorted ? DesignTokens.ink : DesignTokens.mutedInk)
            .padding(.horizontal, EndpointTableLayout.headerPillInset)
            .frame(height: 26)
            .background(
                RoundedRectangle(cornerRadius: DesignTokens.Radius.control, style: .continuous)
                    .fill(DesignTokens.ink.opacity(isSorted ? DesignTokens.Alpha.edge : hovering ? DesignTokens.Alpha.hairline : 0))
            )
            .padding(.horizontal, -EndpointTableLayout.headerPillInset)
            .frame(
                maxWidth: .infinity,
                maxHeight: .infinity,
                alignment: centered ? .center : .leading
            )
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { hovering = $0 }
    }
}

/// One metric column: the percentage beside its bar.

struct TablePressureCell: View {
    let label: String
    let metric: ResourceMetric
    let fraction: Double?
    /// The reading is not this machine's load right now: a keepalive's own hold,
    /// or the last thing seen before the machine went quiet.
    let muted: Bool
    let width: CGFloat

    var body: some View {
        HStack(spacing: 6) {
            Text(percentageLabel(fraction))
                .font(Typography.rowValue)
                .monospacedDigit()
                .foregroundStyle(muted ? DesignTokens.mutedInk : DesignTokens.ink)
                .lineLimit(1)
                .frame(width: EndpointTableLayout.meterFigureWidth, alignment: .leading)
            if fraction != nil {
                PressureMeter(
                    fraction: fraction,
                    color: muted ? DesignTokens.meterMuted : metricColor(metric, fraction),
                    height: EndpointTableLayout.meterHeight
                )
            }
        }
        .frame(width: width)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(label)
        .accessibilityValue(muted ? "\(percentageLabel(fraction))，不代表当前负载" : percentageLabel(fraction))
    }
}

/// The hottest card on a machine, for whoever asked to see it.

struct TableTemperatureCell: View {
    let celsius: Int?
    let width: CGFloat

    var body: some View {
        Text(celsius.map { "\($0) °C" } ?? "—")
            .font(Typography.rowValue)
            .monospacedDigit()
            .foregroundStyle(celsius == nil ? DesignTokens.mutedInk : DesignTokens.ink)
            .lineLimit(1)
            .frame(width: width)
            .accessibilityLabel("GPU 最高温度")
    }
}


private struct EndpointTableRow: View {
    let row: ServerRow
    let store: BrokerStore
    let tier: EndpointTableLayout.Tier
    let columns: Set<EndpointColumn>
    /// nil outside bulk removal, otherwise whether this server is checked.
    let removalMark: Bool?
    let select: () -> Void

    @Environment(\.endpointColumnPlan) private var plan
    @State private var hovering = false
    @State private var showDetails = false

    var body: some View {
        let current = row.current
        let last = row.lastUsage
        Button(action: activate) {
            HStack(spacing: tier.columnSpacing) {
                HStack(spacing: 6) {
                    if let checked = removalMark {
                        Image(systemName: checked ? "checkmark.circle.fill" : "circle")
                            .font(Typography.body)
                            .foregroundStyle(checked ? DesignTokens.danger : DesignTokens.mutedInk)
                    }
                    serverCell
                }
                .frame(minWidth: plan.address, maxWidth: plan.addressFills ? .infinity : plan.address, alignment: .leading)
                .help(removalMark == nil ? tooltip : "点击勾选或取消勾选")
                if tier.showsAssignment, columns.contains(.assignment) {
                    assignmentCell.frame(minWidth: plan.assignment, maxWidth: .infinity, alignment: .leading)
                }
                if tier.showsGPUModel, columns.contains(.cards) {
                    gpuModelCell.frame(width: tier.gpuModelWidth)
                }
                availabilityCell.frame(width: tier.availabilityWidth)
                if columns.contains(.gpuUtilization) {
                    TablePressureCell(label: "GPU 利用率", metric: .gpuUtilization,
                                      fraction: current?.gpuUtilizationFraction ?? last?.gpuUtilization,
                                      muted: row.gpuReadingsAreQuiet || current?.gpuUtilizationFraction == nil, width: plan.pressure)
                }
                if columns.contains(.gpuMemory) {
                    TablePressureCell(label: "显存占用率", metric: .gpuMemory,
                                      fraction: current?.gpuMemoryFraction ?? last?.gpuMemory,
                                      muted: row.gpuReadingsAreQuiet || current?.gpuMemoryFraction == nil, width: plan.pressure)
                }
                if columns.contains(.cpu) {
                    TablePressureCell(label: "CPU 负载", metric: .cpu,
                                      fraction: current?.cpuUtilizationFraction ?? last?.cpu,
                                      muted: current?.cpuUtilizationFraction == nil, width: plan.pressure)
                }
                if columns.contains(.memory) {
                    TablePressureCell(label: "内存占用率", metric: .memory,
                                      fraction: current?.memoryFraction ?? last?.memory,
                                      muted: current?.memoryFraction == nil, width: plan.pressure)
                }
                if columns.contains(.temperature) {
                    TableTemperatureCell(celsius: row.peakTemperature, width: tier.temperatureWidth)
                }
            }
            .padding(.horizontal, EndpointTableLayout.cardPadding)
            .frame(height: EndpointTableLayout.rowHeight)
            .background(DesignTokens.ink.opacity(hovering ? DesignTokens.Alpha.hairline : 0))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { hovering = $0 }
        .sheet(isPresented: $showDetails) {
            if let node = row.node {
                NodeAllocationSheet(store: store, endpoint: row.endpoint, node: node, openServer: select)
            }
        }
        .accessibilityElement(children: .ignore)
        .accessibilityAddTraits(removalMark == true ? [.isButton, .isSelected] : .isButton)
        .accessibilityAction { activate() }
        .accessibilityIdentifier(row.node.map { "scheduler-node-\($0.name)" } ?? "endpoint-row-\(row.endpoint.id)")
        .accessibilityLabel(row.node == nil ? "服务器 \(row.endpoint.sshCommand)" : "节点 \(row.address)")
        .accessibilityValue(accessibilityValue)
    }

    private func activate() {
        if row.node != nil { showDetails = true }
        else { select() }
    }

    private var status: (word: String, color: Color, wordColor: Color) {
        if let node = row.node {
            guard row.nodeObserved else {
                let word = row.online ? "采集延迟" : row.fresh ? row.endpoint.monitorLabel : "本机未更新"
                return (word, DesignTokens.danger, DesignTokens.danger)
            }
            let color = !node.schedulable ? DesignTokens.warning :
                node.freeGPUs > 0 ? DesignTokens.success : DesignTokens.mutedInk
            return (schedulerNodeStateLabel(node.state), color, DesignTokens.mutedInk)
        }
        let value = ServerStatus(endpoint: row.endpoint, gpus: row.gpus, group: row.group, isSnapshotFresh: row.fresh)
        if row.fresh, !row.online, value.tone == .fault, let age = lastReadingAge(row.endpoint) {
            return ("\(value.word) · \(age)", value.color, value.wordColor)
        }
        if !row.delegated, let free = row.free, let limit = row.endpoint.largestAllocatableBlock,
           limit < free, value.tone == .free || value.tone == .working {
            return ("队列优先 · 可申请 \(limit) 张", DesignTokens.loadBlue, DesignTokens.mutedInk)
        }
        return (value.word, value.color, value.wordColor)
    }

    private var serverCell: some View {
        let state = status
        return VStack(alignment: .leading, spacing: 2) {
            HStack(spacing: 6) {
                Text(row.address)
                    .font(Typography.rowPrimary)
                    .foregroundStyle(DesignTokens.ink)
                    .lineLimit(1)
                    .truncationMode(.middle)
                    .textSelection(.enabled)
                if row.node == nil, row.endpoint.workspacePath == nil {
                    Image(systemName: "exclamationmark.triangle.fill")
                        .font(Typography.annotation)
                        .foregroundStyle(DesignTokens.warning)
                        .help("工作区未设置")
                }
            }
            HStack(spacing: 5) {
                Circle().fill(state.color).frame(width: 7, height: 7)
                Text(state.word)
                    .font(Typography.annotation)
                    .foregroundStyle(state.wordColor)
                    .lineLimit(1)
            }
        }
    }

    private var assignmentCell: some View {
        let task = row.assignment
        return VStack(alignment: .leading, spacing: 2) {
            Text(task.title)
                .font(Typography.rowPrimary)
                .foregroundStyle(task.title == "—" ? DesignTokens.mutedInk :
                                 task.title == "占卡异常" ? DesignTokens.danger : DesignTokens.ink)
                .lineLimit(1)
            if let detail = task.detail {
                Text(detail)
                    .font(Typography.annotation)
                    .foregroundStyle(DesignTokens.mutedInk)
                    .lineLimit(1)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .help(row.assignmentHelp)
    }

    private var totalGPUs: Int { row.node?.totalGPUs ?? row.gpus.count }

    private var gpuModelCell: some View {
        VStack(spacing: 4) {
            if totalGPUs > 0, totalGPUs <= 16, row.node != nil || !row.delegated {
                let size: CGFloat = min(11, (tier.gpuModelWidth + 3) / CGFloat(totalGPUs) - 3)
                if row.node == nil, row.online {
                    CardSquares(gpus: row.gpus.sorted { $0.index < $1.index }, size: size)
                } else {
                    HStack(spacing: 3) {
                        ForEach(0..<totalGPUs, id: \.self) { index in
                            CardPip(load: cardLoad(index), size: size)
                        }
                    }
                }
            }
            Text(row.model)
                .font(Typography.annotation)
                .foregroundStyle(DesignTokens.mutedInk)
                .lineLimit(1)
        }
        .frame(maxWidth: .infinity)
        .help(gpuModelDetail)
    }

    /// Scheduler counts do not imply that individual cards were measured.
    private func cardLoad(_ index: Int) -> CardLoad {
        guard let node = row.node, row.nodeObserved else { return .stale }
        guard index < node.allocatedGPUs else { return node.schedulable ? .free : .fault }
        return CardLoad(state: "RUNNING_MANAGED", utilization: row.current?.gpuUtilizationFraction,
                        memory: row.current?.gpuMemoryFraction)
    }

    private var availabilityCell: some View {
        HStack(alignment: .firstTextBaseline, spacing: 1) {
            if let free = row.free {
                Text("\(free)")
                    .font(Typography.rowValue.weight(.semibold))
                    .foregroundStyle(free > 0 ? DesignTokens.ink : DesignTokens.mutedInk)
                Text("/\(totalGPUs)")
                    .font(Typography.annotation)
                    .foregroundStyle(DesignTokens.mutedInk)
            } else {
                Text(availabilityLabel)
                    .font(Typography.rowValue)
                    .foregroundStyle(DesignTokens.mutedInk)
            }
        }
    }

    private var availabilityLabel: String {
        if let free = row.free { return "\(free)/\(totalGPUs)" }
        if !row.online || (row.node != nil && !row.nodeObserved) { return "未确认" }
        return row.node == nil && row.delegated ? "按需" : "—"
    }

    private var gpuModelDetail: String {
        if row.delegated { return row.model }
        guard !row.gpus.isEmpty else { return "未检测到 GPU" }
        let models = Dictionary(grouping: row.gpus, by: \.name)
        return models.keys.sorted().map { "\($0) × \(models[$0]?.count ?? 0)" }.joined(separator: "\n")
    }

    private var tooltip: String {
        var lines = [row.endpoint.sshCommand, status.word, gpuModelDetail]
        if let group = row.group { lines.append("服务器组 \(group.displayName)") }
        if let node = row.node {
            if row.nodeObserved { lines.append("\(node.name) · 已分配 \(node.allocatedGPUs)/\(node.totalGPUs) GPU") }
            lines.append("可申请数量仍需调度器校验 CPU、内存和调度条件")
        } else {
            if !row.online, let detail = row.endpoint.monitorDetail { lines.append(detail) }
            let used = row.gpus.compactMap(\.memoryUsedMiB)
            let total = row.gpus.reduce(0) { $0 + $1.totalVRAMMiB }
            if row.current != nil, total > 0, used.count == row.gpus.count {
                lines.append(String(format: "显存 %.0f / %.0f GB", Double(used.reduce(0, +)) / 1024, Double(total) / 1024))
            }
            if !row.hostFacts.isEmpty { lines.append(row.hostFacts.joined(separator: " · ")) }
            lines.append(row.endpoint.workspacePath ?? "工作区未设置")
            let reviews = row.gpus.filter(gpuHasLegacyWorkloadProcessReview).count
            if reviews > 0 { lines.append("\(reviews) 张任务归属待核对") }
        }
        if let peak = row.peakTemperature { lines.append("最高 \(peak) °C") }
        if row.highPressure { lines.append("主机压力较高") }
        if (!tier.showsAssignment || !columns.contains(.assignment)), row.assignment.title != "—" {
            lines.append(row.assignmentHelp)
        }
        return lines.joined(separator: "\n")
    }

    private var accessibilityValue: String {
        let current = row.current
        let period = current?.averageWindowSeconds.map { "最近 \($0) 秒平均" } ?? "当前值"
        return [
            status.word, row.assignmentHelp, row.model, "空闲 GPU \(availabilityLabel)", period,
            "CPU 负载 \(percentageLabel(current?.cpuUtilizationFraction))",
            "内存占用率 \(percentageLabel(current?.memoryFraction))",
            "GPU 利用率 \(percentageLabel(current?.gpuUtilizationFraction))",
            "显存占用率 \(percentageLabel(current?.gpuMemoryFraction))"
        ].joined(separator: "，")
    }
}

private struct PressureMeter: View {
    let fraction: Double?
    let color: Color
    /// An outer `.frame(height:)` cannot thin this — the inner frame fixes the
    /// capsule and the bar simply overflows its slot — so the height is a
    /// parameter.  Table rows ask for 4; the detail sheet keeps the full 8.
    var height: CGFloat = 8

    private var normalizedFraction: CGFloat {
        CGFloat(min(max(fraction ?? 0, 0), 1))
    }

    var body: some View {
        GeometryReader { proxy in
            Capsule()
                .fill(DesignTokens.ink.opacity(DesignTokens.Alpha.edge))
                .overlay(alignment: .leading) {
                    Capsule()
                        .fill(color)
                        .frame(width: normalizedFraction > 0 ? max(proxy.size.width * normalizedFraction, 3) : 0)
                }
        }
        .frame(height: height)
        .accessibilityHidden(true)
    }
}


