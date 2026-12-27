import AppKit
import Foundation
import SwiftUI
#if canImport(Charts)
import Charts
#endif

struct ServerDetailSheet: View {
    @ObservedObject var store: BrokerStore
    @Environment(\.dismiss) private var dismiss
    let endpointID: String
    @State private var showsMetadata = false
    /// This server's own action failures. The store's error is app-wide, and
    /// showing it here put another server's refusal, or a settings read that
    /// failed, under this server's name until something else succeeded.
    @State private var actionError: String?

    private var endpoint: EndpointRecord? {
        store.snapshot.endpoint(id: endpointID)
    }

    private var gpus: [GPURecord] {
        guard let endpoint else { return [] }
        return store.snapshot.gpus(for: endpoint)
    }

    /// Leases holding at least one of this server's cards. Scope only: it says
    /// nothing about whether any of them may be cleared.
    private var endpointLeases: [LeaseRecord] {
        store.snapshot.leasesByEndpoint[endpointID] ?? []
    }

    private var conflictedLeases: [LeaseRecord] {
        endpointLeases.filter { lease in
            lease.gpuIDs.contains { gpuID in
                gpus.first(where: { $0.id == gpuID })?.state == "CONFLICT"
            }
        }
    }

    /// Leases on this server a person has to look at: either the broker says
    /// the lease can be cleared here, or its cards are in an attribution
    /// conflict somebody has to settle.
    ///
    /// Releasability is never inferred here. Reading it off GPU states is what
    /// invited a person to clear a healthy eight-card claim that merely sat
    /// between two batches of shards -- "no process is running" is not the
    /// same fact as "the holder is finished", and only the broker holds the
    /// second one.
    private var reclaimableLeases: [LeaseRecord] {
        endpointLeases.filter { lease in
            lease.manualRelease.allowed || conflictedLeases.contains(where: { $0.id == lease.id })
        }
    }

    private var reclaimableKeepaliveLeaseIDs: [String] {
        guard let endpoint else { return [] }
        let policyDisabled = endpoint.keepalive.policy == "disabled"
        let ids = gpus.compactMap { gpu -> String? in
            guard let leaseID = gpu.keepalive.leaseID else { return nil }
            // A normal start owns a held per-GPU lease while the helper starts.
            // It is not a stale record. Recovery appears only
            // after the user has asked to stop occupancy but that lease still
            // survives the fresh state projection.
            return policyDisabled ? leaseID : nil
        }
        return Array(Set(ids)).sorted()
    }

    private var isMutating: Bool {
        guard let endpoint else { return false }
        return store.mutatingEndpointIDs.contains(endpoint.id)
    }

    private var occupancyActionStarts: Bool {
        guard let endpoint else { return true }
        // A disabled policy can still have leases left by a partial/uncertain
        // stop. Keep the action as “结束占卡” so a human can retry the
        // authoritative stop instead of being forced through a new start.
        return !endpoint.keepalive.isEnabled && !endpoint.keepalive.isActive && !endpoint.keepalive.hasResidualLease
    }

    private var occupancyActionTitle: String {
        occupancyActionStarts ? "开始占卡" : "结束占卡"
    }

    private var occupancyActionIcon: String {
        occupancyActionStarts ? "shield.fill" : "stop.circle.fill"
    }

    var body: some View {
        if let endpoint {
            detail(endpoint)
        } else {
            ContentUnavailableView("服务器已不在当前快照中", systemImage: "server.rack")
                .task { dismiss() }
        }
    }

    private func detail(_ endpoint: EndpointRecord) -> some View {
        let group = store.snapshot.serverGroup(for: endpoint)
        let status = ServerStatus(
            endpoint: endpoint, gpus: gpus, group: group, isSnapshotFresh: store.freshness == .fresh
        )
        let compact = gpus.isEmpty && endpoint.observationProfile == "linux" && occupancyActionStarts
        return VStack(spacing: 0) {
            HStack(spacing: 16) {
                header(endpoint)
                Spacer(minLength: 0)
                VStack(alignment: .trailing, spacing: 4) {
                    HStack(spacing: 6) {
                        Circle().fill(status.color).frame(width: 7, height: 7)
                        Text(status.word).font(Typography.rowPrimary).foregroundStyle(status.wordColor)
                    }
                    Text(updateMessage(endpoint))
                        .font(Typography.annotation)
                        .monospacedDigit()
                        .foregroundStyle(DesignTokens.mutedInk)
                }
                .accessibilityElement(children: .combine)
                Button("关闭") { dismiss() }
                    .keyboardShortcut(.cancelAction)
                    .accessibilityIdentifier("close-server-detail")
                    .fixedSize()
            }
            .padding(.horizontal, 20)
            .padding(.vertical, 14)
            Divider()
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    serverActions(endpoint)
                    if let actionError {
                        InlineValidation(message: actionError)
                    }
                    alerts(endpoint)
                    serverSummary(endpoint, group: group)
                    allocations
                    if !gpus.isEmpty {
                        ServerGPUMemoryStatusGrid(gpus: gpus)
                    }
                    EndpointTelemetryHistoryPanel(store: store, endpoint: endpoint, cpuOnly: status.confirmedCPUOnly)
                }
                .padding(.horizontal, 20)
                .padding(.top, 14)
                .padding(.bottom, 20)
                .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
        .frame(
            minWidth: 720, idealWidth: 1_040, maxWidth: 1_260,
            minHeight: 420, idealHeight: compact ? 456 : 760, maxHeight: compact ? 480 : 920
        )
        .background(DesignTokens.page)
        .accessibilityElement(children: .contain)
    }

    private func updateMessage(_ endpoint: EndpointRecord) -> String {
        guard store.freshness == .fresh else { return "显示上次数据" }
        if endpoint.monitorStatus == "ONLINE", let last = endpoint.monitorLastSuccessAt {
            return "更新于 \(formattedTimestamp(last))"
        }
        return endpointFooterMessage(endpoint)
    }

    @ViewBuilder
    private var allocations: some View {
        ForEach(endpointLeases) { lease in
            let local = lease.allocations.filter { $0.endpointID == endpointID && $0.releaseGranularity == "allocation" }
            if lease.queueServerID != nil {
                Text("排队作业预留").font(Typography.rowPrimary)
            } else {
                Text("\(lease.projectID) · \(lease.taskReference ?? lease.purpose ?? "未命名任务")")
                    .font(Typography.rowPrimary)
                    .textSelection(.enabled)
            }
            ForEach(local) { allocation in
                AllocationFactsView(allocation: allocation)
            }
        }
        ForEach(store.snapshot.pendingAllocations.filter { $0.endpointID == endpointID }) { allocation in
            AllocationFactsView(allocation: allocation)
        }
    }

    @ViewBuilder
    private func alerts(_ endpoint: EndpointRecord) -> some View {
        if endpoint.monitorStatus != "ONLINE" || endpoint.monitorErrorCode == "host_key_rejected" {
            if endpoint.observationProfile == "linux" {
                ServerVerification(store: store, endpoint: endpoint)
                    .id([endpoint.id, endpoint.version ?? "", endpoint.monitorErrorCode ?? ""])
            } else {
                DetailCallout(
                    icon: endpointStateIcon(endpoint.monitorStatus),
                    color: endpointMonitorStatusColor(endpoint.monitorStatus),
                    message: endpoint.monitorDetail ?? endpoint.monitorLabel
                )
            }
        }

        if endpoint.monitorStatus == "ONLINE", endpoint.keepalive.hasError {
            DetailCallout(
                icon: "exclamationmark.triangle.fill",
                color: DesignTokens.danger,
                message: keepaliveErrorCalloutMessage(endpoint)
            )
        }

        if endpoint.monitorStatus == "ONLINE",
           endpoint.keepalive.isEnabled,
           !endpoint.keepalive.hasError,
           endpoint.keepalive.cooldownRemainingSeconds > 0 {
            DetailCallout(
                icon: "clock.fill",
                color: DesignTokens.interaction,
                message: "约 \(endpoint.keepalive.cooldownMinutes) 分钟后自动恢复占卡，也可点「立即占卡」。"
            )
        }

        if endpoint.workspacePath?.isEmpty ?? true {
            DetailCallout(
                icon: "folder",
                color: DesignTokens.warning,
                message: "远端工作区未设置。请让 Agent 补齐路径。"
            )
        }

        if !reclaimableKeepaliveLeaseIDs.isEmpty {
            ForEach(reclaimableKeepaliveLeaseIDs, id: \.self) { leaseID in
                let gpuCount = gpus.filter { $0.keepalive.leaseID == leaseID }.count
                DetailCallout(
                    icon: "shield.lefthalf.filled.badge.checkmark",
                    color: DesignTokens.warning,
                    message: "占卡已停止，但 \(gpuCount) 张 GPU 仍有遗留占卡租约；确认没有进程后可归还。",
                    actionTitle: isMutating ? "处理中" : "归还遗留占卡",
                    action: {
                        guard !isMutating, confirmEmptyKeepaliveCleanup(gpuCount: gpuCount) else { return }
                        actionError = nil
                        store.clearEmptyConflictedLease(
                            endpointID: endpoint.id,
                            leaseID: leaseID
                        ) { _, error in actionError = error }
                    }
                )
            }
        }

        let conflictedGPUCount = gpus.filter { $0.state == "CONFLICT" }.count
        let legacyWorkloadReviewGPUCount = gpus.filter(gpuHasLegacyWorkloadProcessReview).count
        if !reclaimableLeases.isEmpty {
            ForEach(reclaimableLeases) { lease in
                let conflict = conflictedLeases.contains(where: { $0.id == lease.id })
                let legacyWorkloadReview = lease.gpuIDs.contains { gpuID in
                    gpus.first(where: { $0.id == gpuID }).map(gpuHasLegacyWorkloadProcessReview) ?? false
                }
                // Count the lease's own cards. Filtering by GPU
                // state made an unreachable server -- whose
                // cards all read UNKNOWN_STALE -- announce
                // "有 0 张 GPU", next to a live button.
                let gpuCount = lease.gpuCount
                // The broker waives the emptiness proof only
                // when the machine has stopped answering, so
                // that case may not borrow wording that claims
                // a collection which did not happen.
                let unreachable = endpoint.monitorStatus != "ONLINE"
                let task = lease.taskReference ?? lease.purpose ?? "未命名任务"
                // The broker decides whether this may be
                // cleared. While it says no there is nothing to
                // press: the click would come back with the
                // same refusal, worded the same way.
                let clearAction: (() -> Void)? = lease.manualRelease.allowed
                    ? {
                        guard !isMutating,
                              confirmEmptyLeaseCleanup(lease, conflict: conflict, unreachable: unreachable)
                        else { return }
                        actionError = nil
                        store.clearEmptyConflictedLease(
                            endpointID: endpoint.id,
                            leaseID: lease.id
                        ) { _, error in actionError = error }
                    }
                    : nil
                DetailCallout(
                    icon: conflict
                        ? (legacyWorkloadReview ? "exclamationmark.shield.fill" : "exclamationmark.triangle.fill")
                        : "clock.badge.exclamationmark",
                    color: conflict
                        ? (legacyWorkloadReview ? DesignTokens.warning : DesignTokens.danger)
                        : DesignTokens.interaction,
                    message: conflict
                        ? (legacyWorkloadReview
                            ? "\(lease.projectID) · \(task) 的计算进程发生变化，\(gpuCount) 张 GPU 暂不能申请。进程重启或替换不会触发自动归还或停止任务。请在「任务」页核对。"
                            : "\(lease.projectID) · \(task) 有 \(gpuCount) 张 GPU 的归属待核对，暂不能申请。请在「任务」页核对，任务结束后再归还。")
                        : (unreachable
                            ? "服务器失联，无法确认 \(lease.projectID) · \(task) 的 \(gpuCount) 张 GPU 上是否还有进程。确认任务结束后可结清记录。"
                            : "\(lease.projectID) · \(task) 仍占用 \(gpuCount) 张 GPU，当前未观察到进程。确认任务结束后可归还。"),
                    actionTitle: clearAction == nil
                        ? nil
                        : (isMutating
                            ? "处理中"
                            : (conflict
                                ? "任务结束后清理记录"
                                : (unreachable ? "结清失联服务器的记录" : "归还空闲占用"))),
                    action: clearAction
                )
            }
        } else if conflictedGPUCount > 0 {
            DetailCallout(
                icon: legacyWorkloadReviewGPUCount == conflictedGPUCount
                    ? "exclamationmark.shield.fill"
                    : "exclamationmark.triangle.fill",
                color: legacyWorkloadReviewGPUCount == conflictedGPUCount
                    ? DesignTokens.warning
                    : DesignTokens.danger,
                message: legacyWorkloadReviewGPUCount == conflictedGPUCount
                    ? "\(conflictedGPUCount) 张 GPU 的计算进程发生变化，归属待核对，暂不能申请。任务运行中也可能更换进程，请结合显存和利用率在「任务」页核对。"
                    : "\(conflictedGPUCount) 张 GPU 的归属待核对，暂不能申请。请在「任务」页核对任务状态。"
            )
        }
    }

    private var accessibilityValue: String {
        guard let endpoint else { return "服务器已不在当前快照中" }
        let occupancy = endpoint.keepalive.configured && !gpus.isEmpty
            ? "，占卡\(endpoint.keepalive.label)"
            : ""
        let groupName = store.snapshot.serverGroup(for: endpoint)?.displayName ?? "未分组"
        return "\(endpoint.displayName)，服务器组 \(groupName)，\(gpus.count) 块 GPU\(occupancy)"
    }

    @ViewBuilder
    private func serverSummary(_ endpoint: EndpointRecord, group: ServerGroupRecord?) -> some View {
        let restrictions = applyConstraintFacts(group: group, endpoint: endpoint)
        let hardware = hostFacts(endpoint)
        let workspace = workspaceFacts(endpoint, group: group)
        let delegated = group?.allocation == .delegated || endpoint.schedulerCapacity != nil
        if group?.limits?.leaseEnds == .hardKillAtTimeLimit {
            let duration = group?.limits?.maxLeaseSeconds.map { "最长运行 \(durationLabel($0))，" } ?? ""
            Text("\(duration)到期强制终止任务。")
                .font(Typography.identity)
                .foregroundStyle(DesignTokens.warning)
        }
        if store.freshness == .fresh, endpoint.monitorStatus == "ONLINE", !delegated,
           let limit = endpoint.largestAllocatableBlock, limit < gpus.filter(\.isPubliclyAvailable).count {
            Text("排队任务优先，本机当前可申请 \(limit) 卡。")
                .font(Typography.identity)
        }
        if let note = endpoint.schedulerCapacity?.note, !note.isEmpty {
            groupFact(label: "申请说明", value: note, allowWrap: true)
        }
        if !hardware.isEmpty || !workspace.isEmpty || !restrictions.isEmpty {
            DisclosureGroup(isExpanded: $showsMetadata) {
                HomeCard(padding: 16) {
                    VStack(alignment: .leading, spacing: 12) {
                        if !hardware.isEmpty {
                            metadataFactGrid(hardware)
                        }
                        ForEach(workspace, id: \.0) { fact in
                            groupFact(label: fact.0, value: fact.1, allowWrap: true)
                        }
                        if !restrictions.isEmpty {
                            if !hardware.isEmpty || !workspace.isEmpty { Divider() }
                            metadataFactGrid(restrictions)
                        }
                    }
                }
                .padding(.top, 8)
            } label: {
                HStack {
                    Text("服务器信息").font(Typography.label)
                    Spacer()
                    Text(group?.displayName ?? "未分组")
                        .font(Typography.annotation)
                        .foregroundStyle(DesignTokens.mutedInk)
                        .lineLimit(1)
                    if delegated {
                        Text("按需申请")
                            .font(Typography.annotation)
                            .foregroundStyle(DesignTokens.mutedInk)
                    }
                }
            }
            .accessibilityIdentifier("server-metadata")
        }
    }

    private func workspaceFacts(_ endpoint: EndpointRecord, group: ServerGroupRecord?) -> [(String, String)] {
        guard let group else {
            guard let path = endpoint.workspacePath, !path.isEmpty else { return [] }
            return [("远端工作区", path)]
        }
        var facts = [
            ("组默认工作区", group.workspacePath),
            ("本机路径覆盖", endpoint.workspacePathOverride ?? "未设置，使用组默认路径")
        ]
        if !group.description.isEmpty {
            facts.append(("说明", group.description))
        }
        return facts
    }

    private func hostFacts(_ endpoint: EndpointRecord) -> [(String, String)] {
        var facts: [(String, String)] = []
        if let cores = endpoint.cpuCores {
            facts.append(("CPU 核数", scopedFact(ResourceText.cores(cores), note: endpoint.cpuScopeNote)))
        }
        if let total = endpoint.memoryTotalMiB, total > 0 {
            facts.append(("内存总量", scopedFact(ResourceText.memory(total), note: endpoint.memoryScopeNote)))
        }
        if let peak = gpus.compactMap(\.temperature).max() {
            facts.append(("最高温度", "\(peak) °C"))
        }
        return facts
    }

    private func applyConstraintFacts(group: ServerGroupRecord?, endpoint: EndpointRecord) -> [(String, String)] {
        var facts: [(String, String)] = []
        if group?.limits?.leaseEnds != .hardKillAtTimeLimit, let limit = group?.limits?.maxLeaseSeconds {
            facts.append(("使用时限", durationLabel(limit)))
        }
        // `largest_allocatable_block` is live capacity on one machine right
        // now; `max_gpus_per_lease` is the structural cap.  Never invent the
        // former from the latter when the block is unknown.
        let currentBlock = store.freshness == .fresh ? group?.largestAllocatableBlock : nil
        let leaseMax = group?.limits?.maxGPUsPerLease
            ?? endpoint.schedulerCapacity?.maxGPUsPerLease
        if let currentBlock {
            facts.append(("组内单机当前最多可申请", "\(currentBlock) 卡"))
        }
        if let leaseMax, leaseMax != currentBlock {
            facts.append(("单次上限", "\(leaseMax) 卡"))
        }
        let cpuPerGPU = group?.limits?.cpuCoresPerGPU ?? endpoint.schedulerCapacity?.cpuCoresPerGPU
        let memoryPerGPU = group?.limits?.memoryMiBPerGPU ?? endpoint.schedulerCapacity?.memoryMiBPerGPU
        if let cpuPerGPU {
            facts.append(("每卡 CPU", "\(cpuPerGPU) 核"))
        }
        if let memoryPerGPU {
            facts.append(("每卡内存", memoryMiBLabel(memoryPerGPU)))
        }
        return facts
    }

    private func metadataFactGrid(_ facts: [(String, String)]) -> some View {
        LazyVGrid(
            columns: [GridItem(.adaptive(minimum: 170, maximum: 280), spacing: 12)],
            alignment: .leading,
            spacing: 12
        ) {
            ForEach(facts, id: \.0) { fact in
                groupFact(label: fact.0, value: fact.1)
            }
        }
    }

    private func groupFact(label: String, value: String, allowWrap: Bool = false) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(label)
                .font(Typography.annotation)
                .foregroundStyle(DesignTokens.mutedInk)
            Text(value)
                .font(Typography.rowValue)
                .foregroundStyle(DesignTokens.ink)
                .fixedSize(horizontal: false, vertical: allowWrap)
                .lineLimit(allowWrap ? nil : 1)
                .truncationMode(.middle)
                .textSelection(.enabled)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .accessibilityElement(children: .contain)
    }

    private func header(_ endpoint: EndpointRecord) -> some View {
        SheetTitle(
            icon: endpoint.monitorStatus == "ONLINE" ? "server.rack" : endpointStateIcon(endpoint.monitorStatus),
            title: "服务器详情",
            subtitle: endpoint.loginAddress
        )
        // Combine only the header so VoiceOver can still reach the controls.
        .accessibilityElement(children: .combine)
        .accessibilityValue(accessibilityValue)
    }

    @ViewBuilder
    private func serverActions(_ endpoint: EndpointRecord) -> some View {
        // A missing GPU inventory must never hide the way to stop an existing hold.
        if (gpus.isEmpty && occupancyActionStarts) || !store.supportsEndpointKeepalive {
            serverOperations(endpoint)
        } else {
            ViewThatFits(in: .horizontal) {
                HStack(spacing: 9) {
                    primaryServerActions(endpoint)
                    Spacer(minLength: 0)
                    serverOperations(endpoint)
                }
                VStack(alignment: .leading, spacing: 10) {
                    primaryServerActions(endpoint)
                    serverOperations(endpoint)
                }
            }
        }
    }

    @ViewBuilder
    private func primaryServerActions(_ endpoint: EndpointRecord) -> some View {
        HStack(spacing: 9) {
            if store.supportsEndpointKeepalive {
                Button {
                    if occupancyActionStarts || confirmKeepaliveEnd(activeGPUCount: endpoint.keepalive.activeGPUCount) {
                        actionError = nil
                        store.setEndpointKeepalive(
                            endpoint,
                            enabled: occupancyActionStarts,
                            targets: endpoint.keepalive.targets
                        ) { _, error in
                            actionError = error
                        }
                    }
                } label: {
                    Label(isMutating ? "处理中" : occupancyActionTitle, systemImage: occupancyActionIcon)
                }
                .buttonStyle(SecondaryActionButtonStyle())
                .accessibilityIdentifier("endpoint-keepalive-action")
                .disabled(
                    (gpus.isEmpty && occupancyActionStarts)
                        || !store.allowsEndpointLifecycleMutations
                        || isMutating
                )
                .help(occupancyActionHelp)

                if endpoint.keepalive.isEnabled, endpoint.keepalive.cooldownRemainingSeconds > 0 {
                    Button {
                        actionError = nil
                        store.setEndpointKeepalive(
                            endpoint,
                            enabled: true,
                            targets: endpoint.keepalive.targets
                        ) { _, error in
                            actionError = error
                        }
                    } label: {
                        Label(isMutating ? "处理中" : "立即占卡", systemImage: "shield.fill")
                    }
                    .buttonStyle(SecondaryActionButtonStyle())
                    .accessibilityIdentifier("endpoint-keepalive-start-now")
                    .disabled(
                        gpus.isEmpty
                            || !store.allowsEndpointLifecycleMutations
                            || isMutating
                    )
                    .help("跳过释放后冷却期，立即开始空闲 GPU 的占卡")
                }

                keepaliveTargetsMenu(endpoint)
            }
        }
    }

    /// What held cards are driven to: GPU utilization, VRAM and host memory,
    /// each its own submenu. A running worker keeps the targets it started
    /// with, so a change while cards are held stops and restarts them.
    private func keepaliveTargetsMenu(_ endpoint: EndpointRecord) -> some View {
        let current = endpoint.keepalive.targets
        let when = endpoint.keepalive.isActive
            ? "改动后，正在占卡的卡会先停下再按新目标占上。"
            : "下次占卡时生效。"
        let help = "占卡时把这台服务器拉到的目标：\(current.describe())。\(when)"
        return Menu {
            ForEach(KeepaliveTarget.allCases, id: \.self) { target in
                Menu {
                    ForEach(target.choices, id: \.self) { pct in
                        Button {
                            guard pct != current[target] else { return }
                            actionError = nil
                            store.setEndpointKeepalive(
                                endpoint,
                                enabled: endpoint.keepalive.isEnabled,
                                targets: current.setting(target, to: pct)
                            ) { _, error in
                                actionError = error
                            }
                        } label: {
                            if pct == current[target] {
                                Label("\(pct)%", systemImage: "checkmark")
                            } else {
                                Text("\(pct)%")
                            }
                        }
                    }
                } label: {
                    Text("\(target.label) \(current[target])%")
                }
                .help(target.help)
            }
        } label: {
            Label("占卡目标", systemImage: "gauge.with.dots.needle.67percent")
                .font(Typography.identity.weight(.semibold))
        }
        .menuStyle(.borderlessButton)
        .fixedSize()
        .disabled(gpus.isEmpty || !store.allowsEndpointLifecycleMutations || isMutating)
        .accessibilityIdentifier("endpoint-keepalive-targets")
        .accessibilityLabel("占卡目标")
        .accessibilityValue(current.describe())
        .help(help)
    }

    private func serverOperations(_ endpoint: EndpointRecord) -> some View {
        HStack(spacing: 16) {
            if store.supportsEndpointUpdate && (!store.snapshot.serverGroups.isEmpty || endpoint.serverGroupID != nil) {
                Menu {
                    ForEach(store.snapshot.serverGroups.sorted {
                        $0.displayName.localizedStandardCompare($1.displayName) == .orderedAscending
                    }) { group in
                        Button(group.displayName) { move(endpoint, to: group) }
                            .disabled(endpoint.serverGroupID == group.id)
                    }
                    Divider()
                    Button("未分组") { move(endpoint, to: nil) }
                        .disabled(endpoint.serverGroupID == nil)
                } label: {
                    Label("移到服务器组", systemImage: "folder")
                        .font(Typography.identity.weight(.semibold))
                }
                .menuStyle(.borderlessButton)
                .fixedSize()
                .accessibilityIdentifier("move-server-group")
                .accessibilityLabel("移到服务器组")
                .accessibilityValue(store.snapshot.serverGroup(for: endpoint)?.displayName ?? "未分组")
                .disabled(!store.allowsEndpointLifecycleMutations || isMutating)
            }
            if store.supportsEndpointDelete {
                Button("从 ServerPilot 移除…", role: .destructive) {
                    guard !isMutating, confirmEndpointsDelete([endpoint]) else { return }
                    actionError = nil
                    store.deleteEndpoints([endpoint]) { result in
                        if let failure = result.failureSummary {
                            actionError = failure
                        } else {
                            dismiss()
                        }
                    }
                }
                .buttonStyle(.borderless)
                .font(Typography.identity)
                .foregroundStyle(DesignTokens.mutedInk)
                .fixedSize()
                .accessibilityIdentifier("endpoint-delete-action")
                .disabled(!store.allowsEndpointLifecycleMutations || isMutating)
            }
        }
    }

    private func move(_ endpoint: EndpointRecord, to group: ServerGroupRecord?) {
        guard !isMutating, endpoint.serverGroupID != group?.id else { return }
        let change: ServerMove
        do {
            change = try ServerMove(endpoint, to: group)
        } catch {
            actionError = "无法确认服务器组或工作区路径。请刷新后重试。"
            return
        }

        let alert = NSAlert()
        alert.messageText = "将 \(endpoint.connectionAddress) 移到「\(group?.displayName ?? "未分组")」？"
        if let group {
            let previous = endpoint.workspacePath.flatMap { $0.isEmpty ? nil : $0 } ?? "未设置"
            alert.informativeText = """
            当前工作区为 \(previous)。
            移动后使用组默认路径 \(group.workspacePath)，不再单独设置这台服务器的路径。
            """
        } else {
            alert.informativeText = "移出后保留当前工作区路径 \(change.draft.workspacePath)，不再跟随原组更新。"
        }
        alert.addButton(withTitle: "取消").keyEquivalent = "\r"
        alert.addButton(withTitle: "移动")
        guard alert.runModal() == .alertSecondButtonReturn else { return }
        actionError = nil
        store.moveServers([change]) { failures in
            actionError = failures.first?.message
        }
    }

    private var occupancyActionHelp: String {
        if gpus.isEmpty && occupancyActionStarts { return "尚未确认可占用的 GPU。" }
        guard store.allowsEndpointLifecycleMutations else { return store.endpointLifecycleMutationUnavailableReason }
        return occupancyActionStarts
            ? "开始这台服务器上空闲 GPU 的占卡"
            : "结束整台服务器的占卡：正在占卡的 GPU 会一起停止，不会停止正在运行的任务。腾卡不必关它——Agent 申请时会自动让出所需的卡"
    }

    private func keepaliveErrorCalloutMessage(_ endpoint: EndpointRecord) -> String {
        let count = endpoint.keepalive.errorGPUCount
        let scope = count > 0 ? "\(count) 张 GPU " : ""
        return "\(scope)自动占卡异常，请让 Agent 排查。"
    }
}


struct GPUMemoryGlyph: View {
    let gpu: GPURecord
    let diameter: CGFloat

    private var memoryFraction: Double? {
        guard gpu.memoryUsedMiB != nil, gpu.totalVRAMMiB > 0 else { return nil }
        return min(max(gpu.memoryFraction, 0), 1)
    }

    private var memoryColor: Color {
        metricColor(.gpuMemory, memoryFraction)
    }

    var body: some View {
        ZStack {
            Circle()
                .stroke(DesignTokens.ink.opacity(DesignTokens.Alpha.edge), lineWidth: 4)

            if let memoryFraction {
                Circle()
                    .trim(from: 0, to: memoryFraction)
                    .stroke(memoryColor, style: StrokeStyle(lineWidth: 4, lineCap: .round))
                    .rotationEffect(.degrees(-90))
                Circle()
                    .fill(memoryColor.opacity(DesignTokens.Alpha.fill))
                    .frame(width: diameter * 0.56, height: diameter * 0.56)
            } else {
                Circle()
                    .stroke(DesignTokens.mutedInk.opacity(DesignTokens.Alpha.muted), style: StrokeStyle(lineWidth: 2, dash: [3, 3]))
            }

            Text("\(gpu.index)")
                .font(Typography.identity.weight(.semibold))
                .foregroundStyle(DesignTokens.ink)
        }
        .frame(width: diameter, height: diameter)
        .accessibilityHidden(true)
    }
}


func gpuMemoryPercent(_ gpu: GPURecord) -> String {
    guard gpu.memoryUsedMiB != nil, gpu.totalVRAMMiB > 0 else { return "—" }
    return "\(Int((min(max(gpu.memoryFraction, 0), 1) * 100).rounded()))%"
}


struct GPUDetailMetric: View {
    let label: String
    let value: String
    let accent: Color

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Circle()
                .fill(accent)
                .frame(width: 7, height: 7)
            Text(value)
                .font(Typography.label)
                .foregroundStyle(DesignTokens.ink)
                .lineLimit(1)
            Text(label)
                .font(Typography.annotation)
                .foregroundStyle(DesignTokens.mutedInk)
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(DesignTokens.surface.opacity(0.76), in: RoundedRectangle(cornerRadius: DesignTokens.Radius.panel, style: .continuous))
    }
}


struct DetailCallout: View {
    let icon: String
    let color: Color
    let message: String
    let actionTitle: String?
    let action: (() -> Void)?

    init(
        icon: String,
        color: Color,
        message: String,
        actionTitle: String? = nil,
        action: (() -> Void)? = nil
    ) {
        self.icon = icon
        self.color = color
        self.message = message
        self.actionTitle = actionTitle
        self.action = action
    }

    var body: some View {
        HStack(spacing: 10) {
            Label(message, systemImage: icon)
                .font(Typography.identity)
                .foregroundStyle(DesignTokens.ink)
                .frame(maxWidth: .infinity, alignment: .leading)
            if let actionTitle, let action {
                Button(actionTitle, action: action)
                    .buttonStyle(.borderless)
                    .font(Typography.annotation.weight(.semibold))
                    .foregroundStyle(DesignTokens.ink)
                    .fixedSize()
            }
        }
        .padding(14)
        .background(
            color.opacity(DesignTokens.Alpha.fill),
            in: RoundedRectangle(cornerRadius: DesignTokens.Radius.panel, style: .continuous)
        )
    }
}

