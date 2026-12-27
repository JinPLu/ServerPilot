import SwiftUI

/// Who is using what, and whether anything is at risk.  One card per task: a
/// project of one Agent holding everything is the usual case, so grouping by
/// project hid exactly the thing a person came to read.
struct ResourceUsageDashboard: View {
    @ObservedObject var store: BrokerStore
    @State private var history = JobHistory()

    private var historyRequest: JobHistory.Request? {
        guard store.freshness == .fresh, store.canRefresh else { return nil }
        return history.request(refreshedAt: store.lastUpdated, windowVisible: store.windowVisible)
    }

    var body: some View {
        let request = historyRequest
        content.task(id: request) {
            guard let request else { return }
            if history.needsDebounce {
                do { try await Task.sleep(for: .milliseconds(220)) } catch { return }
            }
            guard !Task.isCancelled, request == historyRequest else { return }
            let response = await store.jobHistory(request.query)
            guard !Task.isCancelled, request == historyRequest else { return }
            history.receive(response, for: request)
        }
    }

    @ViewBuilder
    private var content: some View {
        let jobs = store.snapshot.jobsByState
        let leases = store.snapshot.taskLeases
            .sorted { ($0.issuedAt ?? "") > ($1.issuedAt ?? "") }
        let held = store.snapshot.leases.filter(\.isCurrentWorkload)
        let reserved = held.filter { $0.queueServerID != nil }.reduce(0) { $0 + $1.gpuCount }
        let hasLiveWork = !leases.isEmpty || !jobs.activeByID.isEmpty || reserved > 0
        let needsTrends = !leases.isEmpty && store.windowVisible && store.freshness == .fresh
        if store.freshness == .waiting {
            ProgressView("正在读取任务").frame(maxWidth: .infinity, maxHeight: .infinity)
        } else if store.freshness == .failed {
            ContentUnavailableView("无法读取任务", systemImage: "wifi.exclamationmark")
        } else if !hasLiveWork && history.page == nil && !history.failed && historyRequest != nil {
            ProgressView("正在读取作业结果").frame(maxWidth: .infinity, maxHeight: .infinity)
        } else if !hasLiveWork && history.page == nil && store.freshness == .stale {
            ContentUnavailableView("暂时无法读取作业结果", systemImage: "wifi.exclamationmark")
        } else if !hasLiveWork && !history.failed && (history.page?.count(.all) ?? 0) == 0 {
            ContentUnavailableView(store.freshness == .stale ? "上次更新时没有任务" : "暂无任务", systemImage: "list.bullet.rectangle",
                                   description: Text("这里会显示进行中的任务和近 24 小时结束的作业。"))
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        } else {
            ScrollViewReader { proxy in
                ScrollView {
                    VStack(alignment: .leading, spacing: 18) {
                        if hasLiveWork {
                            summary(jobs, leases: leases, used: held.reduce(0) { $0 + $1.gpuCount } - reserved, reserved: reserved, proxy: proxy)
                            TimelineView(.periodic(from: .now, by: 30)) { context in
                                VStack(alignment: .leading, spacing: 18) {
                                    if let oldest = jobs.activeByID.values.compactMap(\.syncedAt).min(),
                                       context.date.timeIntervalSince(oldest) >= 120 {
                                        Label("队列上次同步于 \(clock(oldest))，重新连接后更新进度", systemImage: "server.rack")
                                            .font(Typography.annotation)
                                            .foregroundStyle(DesignTokens.mutedInk)
                                    }
                                    LaneTimeline(store: store, now: context.date)
                                    JobListSection(store: store, title: "运行中的作业", jobs: jobs.running, now: context.date)
                                    JobListSection(store: store, title: "排队中", jobs: jobs.queued, now: context.date)
                                    section("需要留意", leases: leases.filter { $0.runtimeState != "RUNNING" })
                                    section("运行中的任务", leases: leases.filter { $0.runtimeState == "RUNNING" })
                                }
                            }
                        }
                        if history.failed {
                            HStack {
                                let message = history.matchesQuery ? "更新失败，显示上次作业结果" : "无法读取作业结果"
                                Label(message, systemImage: "exclamationmark.triangle")
                                    .foregroundStyle(DesignTokens.warning)
                                Button("重试") { history.retryPage() }
                                    .buttonStyle(.link)
                                    .disabled(store.freshness != .fresh)
                            }
                            .font(Typography.annotation)
                        }
                        if let page = history.page, page.count(.all) > 0 {
                            JobHistorySection(
                                snapshot: store.snapshot, history: $history, page: page,
                                canRefresh: store.freshness == .fresh
                            )
                            .id("ended-jobs-section")
                        }
                    }
                    .padding(.horizontal, 24)
                    .padding(.vertical, 20)
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
            }
            .accessibilityElement(children: .contain)
            .task(id: needsTrends) {
                if needsTrends { await store.followTaskTrends() }
            }
        }
    }

    private func summary(_ jobs: JobSections, leases: [LeaseRecord], used: Int, reserved: Int, proxy: ScrollViewProxy) -> some View {
        var parts: [String] = []
        if !leases.isEmpty { parts.append("\(leases.count) 个任务") }
        if !jobs.running.isEmpty { parts.append("\(jobs.running.count) 个作业处理中") }
        if !jobs.queued.isEmpty { parts.append("\(jobs.queued.count) 个排队") }
        if used > 0 { parts.append("占用 \(used) 张卡") }
        if reserved > 0 { parts.append("队列预留 \(reserved) 张卡") }
        return HStack(alignment: .firstTextBaseline, spacing: 14) {
            Text(parts.joined(separator: " · "))
                .foregroundStyle(DesignTokens.mutedInk)
                .help("点击作业名查看能否离线继续。")
            if let page = history.page, page.count(.all) > 0 {
                let failed = page.count(.failed)
                Button {
                    proxy.scrollTo("ended-jobs-section", anchor: .top)
                } label: {
                    HStack(spacing: 6) {
                        Text("近 24 小时结束 \(page.count(.all)) 个")
                        if failed > 0 { Text("· 失败 \(failed)").foregroundStyle(DesignTokens.danger) }
                        Image(systemName: "arrow.down")
                    }
                    .foregroundStyle(DesignTokens.interaction)
                }
                .buttonStyle(.plain)
                .help("查看近 24 小时结束的作业")
            }
        }
        .font(Typography.annotation)
        .monospacedDigit()
    }

    @ViewBuilder
    private func section(_ title: String, leases: [LeaseRecord]) -> some View {
        if !leases.isEmpty {
            VStack(alignment: .leading, spacing: 8) {
                Text(title)
                    .font(Typography.sectionTitle)
                    .foregroundStyle(DesignTokens.ink)
                    .accessibilityAddTraits(.isHeader)
                ForEach(leases) { lease in
                    TaskCard(store: store, lease: lease)
                }
            }
        }
    }
}

private struct TaskCard: View {
    @ObservedObject var store: BrokerStore
    let lease: LeaseRecord

    private var isRunning: Bool { lease.runtimeState == "RUNNING" }
    private var title: String { lease.taskReference ?? lease.purpose ?? "未命名任务" }

    private var cards: [GPURecord] { lease.gpuIDs.compactMap { store.snapshot.gpu(id: $0) } }

    /// One line per server: a lease of eight cards is one fact, not eight.
    private var servers: [(id: String, address: String, gpus: [GPURecord])] {
        let grouped = Dictionary(grouping: cards, by: \.endpointID)
        return grouped.keys.sorted().map { endpointID in
            let gpus = (grouped[endpointID] ?? []).sorted { $0.index < $1.index }
            let address = store.snapshot.endpoint(id: endpointID)?.connectionAddress ?? endpointID
            return (endpointID, address, gpus)
        }
    }

    private var stateWord: String {
        if isRunning { return CardVocabulary.label(forState: "RUNNING_MANAGED") }
        return lease.stateLabel == "使用中" ? CardVocabulary.label(forState: "HELD") : lease.stateLabel
    }

    private var stats: [(value: String, label: String)] {
        var answer = [(value: "\(lease.gpuCount)", label: "张卡")]
        if let held = secondsSince(lease.issuedAt) {
            answer.append((elapsedLabel(held), "已持有"))
        }
        if !isRunning {
            if let quiet = secondsSince(lease.lastProcessObservedAt) {
                answer.append((elapsedLabel(quiet), "距上次观测"))
            } else {
                answer.append(("尚未", "看到进程"))
            }
        } else if let declared = lease.declaredDurationSeconds {
            answer.append((durationLabel(declared), "声明时长"))
        } else {
            answer.append(("未声明", "时长"))
        }
        return answer
    }

    var body: some View {
        let servers = self.servers
        let serverTrend = servers.count == 1 && store.freshness == .fresh ? store.utilizationTrends.servers[servers[0].id] : nil
        HomeCard(padding: 16) {
            VStack(alignment: .leading, spacing: 10) {
                HStack(alignment: .top, spacing: 22) {
                    VStack(alignment: .leading, spacing: 10) {
                        VStack(alignment: .leading, spacing: 3) {
                            HStack(alignment: .firstTextBaseline, spacing: 10) {
                                // A task's name reads the same here, in the
                                // job rows and on the chart; 15 pt belongs to
                                // section titles and this card's figures.
                                Text(title)
                                    .font(Typography.rowPrimary)
                                    .foregroundStyle(DesignTokens.ink)
                                    .lineLimit(2)
                                    .help(title)
                                HStack(spacing: 5) {
                                    Circle()
                                        .fill(isRunning ? DesignTokens.loadBlue : DesignTokens.warning)
                                        .frame(width: 7, height: 7)
                                        .accessibilityHidden(true)
                                    Text(stateWord)
                                        .font(Typography.annotation)
                                        .foregroundStyle(DesignTokens.mutedInk)
                                }
                                .fixedSize()
                            }
                            Text("\(lease.holderLabel) · \(lease.projectID)")
                                .font(Typography.annotation)
                                .foregroundStyle(DesignTokens.mutedInk)
                                .lineLimit(1)
                        }
                        HStack(spacing: 22) {
                            ForEach(stats, id: \.label) { stat in
                                VStack(alignment: .leading, spacing: 1) {
                                    Text(stat.value)
                                        .font(Typography.sectionTitle)
                                        .monospacedDigit()
                                        .foregroundStyle(DesignTokens.ink)
                                    Text(stat.label)
                                        .font(Typography.annotation)
                                        .foregroundStyle(DesignTokens.mutedInk)
                                }
                                .accessibilityElement(children: .combine)
                            }
                        }
                        ForEach(servers, id: \.id) { server in
                            HStack(spacing: 10) {
                                Text(server.address)
                                    .font(Typography.rowPrimary)
                                    .foregroundStyle(DesignTokens.ink)
                                    .lineLimit(1)
                                CardSquares(gpus: server.gpus, size: 11)
                                    .fixedSize()
                            }
                        }
                    }
                    Spacer(minLength: 0)
                    if let serverTrend, serverTrend.hasData {
                        VStack(alignment: .leading, spacing: 5) {
                            HStack(alignment: .firstTextBaseline) {
                                Text("所在服务器 · 近 1 小时")
                                    .font(Typography.annotation)
                                    .foregroundStyle(DesignTokens.mutedInk)
                                Spacer(minLength: 6)
                                Text(percentageLabel(serverTrend.current))
                                    .font(Typography.rowValue)
                                    .foregroundStyle(DesignTokens.ink)
                            }
                            Sparkline(
                                points: serverTrend.points,
                                color: isRunning ? DesignTokens.chartLine : DesignTokens.quietBar,
                                lineWidth: 2
                            )
                            .frame(height: 52)
                        }
                        .frame(width: 220)
                        .accessibilityElement(children: .ignore)
                        .accessibilityLabel("所在服务器近 1 小时的 GPU 利用率")
                        .accessibilityValue(percentageLabel(serverTrend.current))
                    }
                    let returning = lease.returnPending || store.releasingLeaseIDs.contains(lease.id)
                    Button(returning ? "归还中" : "归还", action: release)
                        .buttonStyle(SecondaryActionButtonStyle())
                        .disabled(!store.allowsMutations || returning)
                        .help(returnHelp)
                        .fixedSize()
                }
                ForEach(lease.allocations.filter { $0.releaseGranularity == "allocation" }) { allocation in
                    AllocationFactsView(allocation: allocation)
                }
            }
        }
        .accessibilityElement(children: .contain)
    }

    private var returnHelp: String {
        if lease.returnPending { return "正在确认归还结果，不会重复停止进程" }
        if !store.allowsMutations { return store.mutationUnavailableReason }
        if lease.allocations.contains(where: { $0.releaseGranularity == "allocation" }) {
            return "归还整个分配，提供方可能终止其中的程序"
        }
        return "归还 GPU，并结束这个任务卡上的进程"
    }

    private func release() {
        let processes = store.snapshot.processesToStop(holding: lease)
        guard confirmLeaseRelease(lease, processes: processes) else { return }
        store.releaseLease(lease, confirmedProcesses: processes.ending + processes.leaving) { _, _ in }
    }
}
