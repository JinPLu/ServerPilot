import AppKit
import Foundation
import SwiftUI

struct StableRecordSelection: Identifiable, Equatable {
    let id: String
}

enum DashboardSection: Hashable {
    case servers, group(String), tasks, settings

    var groupID: String? {
        if case let .group(id) = self { return id }
        return nil
    }
}

struct NativeBrokerRoot: View {
    @ObservedObject var store: BrokerStore
    @ObservedObject private var contrast = ContrastState.shared
    @State private var showAddServer = false
    @State private var groupSheet: ServerGroupSheetMode?
    @State private var selectedEndpoint: StableRecordSelection?
    @State private var editingEndpoint: StableRecordSelection?
    @State private var section: DashboardSection = .servers

    @ViewBuilder
    private var page: some View {
        switch section {
        case .servers, .group:
            ResourcesDashboard(
                store: store,
                groupID: section.groupID,
                manageGroups: { groupSheet = .list },
                openEndpoint: { selectedEndpoint = StableRecordSelection(id: $0.id) }
            )
        case .tasks:
            ResourceUsageDashboard(store: store)
        case .settings:
            SettingsDashboard(store: store)
        }
    }

    var body: some View {
        // Keyed on the contrast generation: SwiftUI holds a resolved colour for
        // a view body's lifetime, so toggling Increase Contrast has to rebuild
        // the tree for the redrawn tokens to be read.
        rootBody.id(contrast.generation)
    }

    private var rootBody: some View {
        GeometryReader { proxy in
            let compactNavigation = proxy.size.width < 1100
            let sidebarWidth: CGFloat = compactNavigation ? 60 : 216

            // The system's own sidebar column: its material is what the OS draws
            // for every other app, and everything carrying data stays opaque.
            NavigationSplitView(columnVisibility: .constant(.all)) {
                AppSidebar(
                    store: store,
                    selectedSection: section,
                    compact: compactNavigation,
                    navigate: { section = $0 },
                    openGroupSheet: { groupSheet = $0 }
                )
                .toolbar(removing: .sidebarToggle)
                .navigationSplitViewColumnWidth(min: sidebarWidth, ideal: sidebarWidth, max: sidebarWidth)
            } detail: {
                VStack(spacing: 0) {
                    AppToolbar(
                        store: store,
                        selectedSection: section,
                        addServer: { showAddServer = true },
                        refresh: store.reload
                    )
                    .fixedSize(horizontal: false, vertical: true)
                    FeedbackBanner(store: store)
                    page.id(section)
                        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .clipped()
                .background(AmbientBackground())
                // The header runs to the top of the window, where the title bar would be.
                .ignoresSafeArea(.container, edges: .top)
            }
            .navigationSplitViewStyle(.balanced)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .tint(DesignTokens.interaction)
        .sheet(isPresented: $showAddServer) {
            AddServerSheet(store: store)
        }
        .sheet(item: $groupSheet) { opening in
            ManageServerGroupsSheet(store: store, opening: opening)
        }
        .sheet(item: $selectedEndpoint) { selection in
            ServerDetailSheet(
                store: store,
                endpointID: selection.id,
                edit: {
                    selectedEndpoint = nil
                    DispatchQueue.main.async {
                        editingEndpoint = selection
                    }
                }
            )
        }
        .sheet(item: $editingEndpoint) { selection in
            if let endpoint = store.snapshot.endpoint(id: selection.id) {
                EditServerSheet(store: store, endpoint: endpoint) {
                    selectedEndpoint = nil
                    editingEndpoint = nil
                }
            }
        }
        .onReceive(NotificationCenter.default.publisher(for: .serverPilotOpenSettings)) { _ in
            section = .settings
        }
        .onChange(of: store.snapshot.serverGroups.map(\.id)) { _, ids in
            if let id = section.groupID, !id.isEmpty, !ids.contains(id) { section = .servers }
        }
        .onChange(of: store.snapshot.ungroupedEndpoints.isEmpty) { _, empty in
            if empty && section == .group("") { section = .servers }
        }
        .onChange(of: store.snapshot.endpoints.map(\.id)) { _, ids in
            if let selectedEndpoint, !ids.contains(selectedEndpoint.id) { self.selectedEndpoint = nil }
            if let editingEndpoint, !ids.contains(editingEndpoint.id) { self.editingEndpoint = nil }
        }
    }
}


private struct AppSidebar: View {
    @ObservedObject var store: BrokerStore
    let selectedSection: DashboardSection
    let compact: Bool
    let navigate: (DashboardSection) -> Void
    let openGroupSheet: (ServerGroupSheetMode) -> Void

    private var canMutateGroups: Bool {
        store.allowsMutations && store.supportsServerGroupCRUD
    }

    private func fleetBadge(_ fleet: ServerFleet) -> (text: String?, dot: Color?, help: String) {
        guard !fleet.servers.isEmpty else { return (nil, nil, "\(fleet.name) · 暂无服务器") }
        guard store.freshness == .fresh else { return ("—", nil, "\(fleet.name) · 数据未更新") }
        let online = fleet.servers.filter { $0.monitorStatus == "ONLINE" }
        guard !online.isEmpty else {
            let failed = fleet.servers.allSatisfy { $0.monitorStatus == "ERROR" }
            return failed ? ("离线", DesignTokens.danger, "\(fleet.name) · 全部离线")
                          : ("待更新", DesignTokens.warning, "\(fleet.name) · 暂无最新读数")
        }
        let group = store.snapshot.serverGroup(id: fleet.id)
        if group?.allocation == .delegated || online.contains(where: { $0.schedulerCapacity != nil }) {
            let summary = endpointGroupCapacitySummary(fleet.servers, group: group, store: store)
            return ("按需", nil, "\(fleet.name) · \(summary)")
        }
        let counts = endpointGPUAvailabilitySummary(fleet.servers, store: store)
        guard counts.total > 0 else {
            return ("\(online.count) 台", nil, "\(fleet.name) · \(online.count) 台在线")
        }
        let dot = counts.available > 0 ? DesignTokens.success : DesignTokens.loadBlue
        return ("\(counts.available)/\(counts.total)", dot, "\(fleet.name) · 空闲 \(counts.available) / 共 \(counts.total) 张卡")
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            Color.clear.frame(height: 8)

            SidebarSelection(title: "服务器", systemImage: "server.rack", selected: selectedSection == .servers || (compact && selectedSection.groupID != nil), compact: compact) {
                navigate(.servers)
            }
            let count = store.freshness == .fresh ? store.snapshot.activeTaskCount : 0
            SidebarSelection(title: "任务", systemImage: "list.bullet.rectangle", badge: count == 0 ? nil : String(count), selected: selectedSection == .tasks, compact: compact) {
                navigate(.tasks)
            }

            if !compact {
                HStack(spacing: 4) {
                    Text("服务器组")
                        .font(Typography.annotation.weight(.semibold))
                        .foregroundStyle(DesignTokens.mutedInk)
                        .accessibilityAddTraits(.isHeader)
                    Spacer(minLength: 4)
                    Button {
                        openGroupSheet(.create)
                    } label: {
                        Image(systemName: "plus")
                            .font(Typography.annotation.weight(.semibold))
                    }
                    .buttonStyle(IconActionButtonStyle())
                    .disabled(!canMutateGroups)
                    .help(canMutateGroups ? "新建服务器组" : store.mutationUnavailableReason)
                    .accessibilityLabel("新建服务器组")
                }
                .padding(.leading, 20)
                .padding(.trailing, 12)
                .padding(.top, 10)
                ScrollView {
                    VStack(spacing: 2) {
                        ForEach(serverFleets(in: store.snapshot)) { fleet in
                            let indicator = fleetBadge(fleet)
                            SidebarSelection(
                                title: fleet.name,
                                systemImage: nil,
                                badge: indicator.text,
                                badgeDot: indicator.dot,
                                helpText: indicator.help,
                                selected: selectedSection == .group(fleet.id),
                                compact: false
                            ) {
                                navigate(.group(fleet.id))
                            }
                            .contextMenu {
                                if !fleet.id.isEmpty {
                                    Button("编辑服务器组…") { openGroupSheet(.edit(fleet.id)) }
                                        .disabled(!canMutateGroups)
                                }
                                Button("新建服务器组…") { openGroupSheet(.create) }
                                    .disabled(!canMutateGroups)
                                Divider()
                                Button("管理服务器组…") { openGroupSheet(.list) }
                            }
                        }
                    }
                }
            } else {
                Spacer(minLength: 16)
            }

            SidebarSelection(title: "设置", systemImage: "gearshape", selected: selectedSection == .settings, compact: compact) {
                navigate(.settings)
            }
        }
        .padding(.bottom, 10)
        .frame(maxHeight: .infinity, alignment: .top)
    }
}


private struct SidebarSelection: View {
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var hovering = false
    let title: String
    let systemImage: String?
    var badge: String? = nil
    var badgeDot: Color? = nil
    var helpText: String? = nil
    let selected: Bool
    let compact: Bool
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            HStack(spacing: 9) {
                if let systemImage {
                    Image(systemName: systemImage)
                        .font(Typography.body)
                        .foregroundStyle(selected ? DesignTokens.ink : DesignTokens.mutedInk)
                        .frame(width: 18)
                }
                if !compact {
                    Text(title)
                        .font(Typography.body.weight(selected ? .semibold : .regular))
                        .foregroundStyle(DesignTokens.ink)
                        .lineLimit(1)
                    Spacer(minLength: 4)
                    if let badge {
                        HStack(spacing: 5) {
                            if let badgeDot {
                                Circle()
                                    .fill(badgeDot)
                                    .frame(width: 6, height: 6)
                                    .accessibilityHidden(true)
                            }
                            Text(badge)
                                .font(Typography.annotation)
                                .monospacedDigit()
                                .foregroundStyle(DesignTokens.mutedInk)
                        }
                    }
                }
            }
            .padding(.horizontal, compact ? 0 : 10)
            .frame(height: 32)
            .frame(maxWidth: .infinity)
            .background(
                DesignTokens.ink.opacity(selected ? DesignTokens.Alpha.edge : (hovering ? DesignTokens.Alpha.hairline : 0)),
                in: RoundedRectangle(cornerRadius: DesignTokens.Radius.control, style: .continuous)
            )
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .padding(.horizontal, compact ? 8 : 10)
        .help(helpText ?? title)
        .accessibilityLabel(title)
        .accessibilityValue(selected ? "当前页面" : (badge ?? "未选中"))
        .onHover { hovering = $0 }
        .animation(reduceMotion ? nil : .easeOut(duration: 0.14), value: hovering)
    }
}


private struct AppToolbar: View {
    @ObservedObject var store: BrokerStore
    let selectedSection: DashboardSection
    let addServer: () -> Void
    let refresh: () -> Void

    var body: some View {
        HStack(alignment: .center, spacing: 8) {
            Text(title)
                .font(Typography.screenTitle)
                .foregroundStyle(DesignTokens.ink)
                .lineLimit(1)
                .truncationMode(.middle)
                .help(title)
            Text(statusText)
                .font(Typography.annotation)
                .foregroundStyle(store.freshness == .failed || store.freshness == .stale ? DesignTokens.danger : DesignTokens.mutedInk)
                .lineLimit(1)
                .fixedSize()
                .help(store.freshness == .fresh ? statusText : (store.errorMessage ?? statusText))
                .padding(.leading, 6)
            Spacer(minLength: 14)
            Button(action: refresh) {
                // Pulse refreshes every few seconds, so this must not react to
                // a refresh a person did not ask for.
                Image(systemName: "arrow.clockwise")
                    .font(Typography.identity)
            }
            .buttonStyle(IconActionButtonStyle())
            .disabled(!store.canRefresh)
            .keyboardShortcut("r", modifiers: [.command])
            .help(store.canRefresh ? "更新资源数据" : "测试数据不能刷新")
            .accessibilityLabel("更新资源数据")
            .accessibilityValue(store.isRefreshing ? "正在更新" : (store.canRefresh ? "可以更新" : "测试数据"))
            if selectedSection == .servers || selectedSection.groupID != nil {
                Button(action: addServer) {
                    Text("添加服务器")
                }
                .buttonStyle(PrimaryActionButtonStyle())
                .disabled(!store.allowsMutations)
                .help(store.allowsMutations ? "添加服务器到本机资源池" : store.mutationUnavailableReason)
                .accessibilityLabel("添加服务器")
            }
        }
        .padding(.horizontal, 24)
        .frame(minHeight: 52)
        .overlay(alignment: .bottom) {
            Rectangle()
                .fill(DesignTokens.surfaceStroke)
                .frame(height: 1)
                .accessibilityHidden(true)
        }
    }

    private var statusText: String {
        switch store.freshness {
        case .waiting: return store.isConnected ? "正在读取资源" : "正在连接"
        case .failed: return "本机服务未响应"
        case .stale: return "连接已中断 · 显示上次数据"
        case .fresh: return store.lastUpdated.map { "更新于 \(clock($0))" } ?? "已连接"
        }
    }

    private var title: String {
        switch selectedSection {
        case .servers: return "服务器"
        case .group(let id): return store.snapshot.serverGroup(id: id)?.displayName ?? "未分组"
        case .tasks: return "任务"
        case .settings: return "设置"
        }
    }
}


struct NoticeBanner: View {
    let message: String
    let color: Color
    let icon: String

    var body: some View {
        Label(message, systemImage: icon)
            .font(Typography.rowPrimary)
            .foregroundStyle(DesignTokens.ink)
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal, 14)
            .padding(.vertical, 11)
            .background(color.opacity(DesignTokens.Alpha.fill), in: RoundedRectangle(cornerRadius: DesignTokens.Radius.panel, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: DesignTokens.Radius.panel, style: .continuous)
                    .stroke(color.opacity(DesignTokens.Alpha.muted), lineWidth: 1)
            )
    }
}

