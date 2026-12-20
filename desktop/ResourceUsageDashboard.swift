import SwiftUI

/// Who is using what, and whether anything is at risk.  One card per task: a
/// project of one Agent holding everything is the usual case, so grouping by
/// project hid exactly the thing a person came to read.
struct ResourceUsageDashboard: View {
    @ObservedObject var store: BrokerStore

    /// A queued job's lease is drawn with its job, not as a task card.
    private var jobLeaseIDs: Set<String> { Set(store.snapshot.jobs.compactMap(\.leaseID)) }

    private var ordered: [LeaseRecord] {
        store.snapshot.leases
            .filter { !jobLeaseIDs.contains($0.id) && $0.queueServerID == nil }
            .sorted { ($0.issuedAt ?? "") > ($1.issuedAt ?? "") }
    }

    /// A task holding cards with nothing running is what a person can act on.
    private var quiet: [LeaseRecord] { ordered.filter { $0.runtimeState != "RUNNING" } }
    private var running: [LeaseRecord] { ordered.filter { $0.runtimeState == "RUNNING" } }

    private var queuedJobs: [JobRecord] {
        store.snapshot.jobs.filter(\.isQueued).sorted { ($0.position ?? .max) < ($1.position ?? .max) }
    }
    private var runningJobs: [JobRecord] { store.snapshot.jobs.filter(\.isRunning) }
    private var endedJobs: [JobRecord] {
        store.snapshot.jobs.filter(\.hasEnded).sorted { ($0.endedAt ?? .distantPast) > ($1.endedAt ?? .distantPast) }
    }
    private var succeededTodayCount: Int { endedJobs.filter { $0.state == "succeeded" }.count }
    private var failedTodayCount: Int { endedJobs.filter { ["failed", "lost"].contains($0.state) }.count }

    /// Since when this Mac has not heard from the queue it heard from longest ago.
    private var queueNotice: String {
        let base = "排队作业由各服务器自己按顺序启动，这台 Mac 合盖或离开内网时照常运行"
        let active = queuedJobs + runningJobs
        guard let oldest = active.compactMap(\.syncedAt).min(),
              Date().timeIntervalSince(oldest) >= 120 else { return base + "。" }
        return base + "；最近一次同步在 " + oldest.formatted(date: .omitted, time: .shortened) + "，回来后补上进度。"
    }

    private var heldCards: Int { store.snapshot.leases.reduce(0) { $0 + $1.gpuCount } }

    var body: some View {
        if ordered.isEmpty && store.snapshot.jobs.isEmpty {
            ContentUnavailableView("当前没有资源分配。", systemImage: "square.stack.3d.up.slash")
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        } else {
            ScrollViewReader { proxy in
                ScrollView {
                    // Progress and the line at now move with the clock, not only
                    // when the server's data changes.
                    TimelineView(.periodic(from: .now, by: 30)) { context in
                        VStack(alignment: .leading, spacing: 18) {
                            HStack(alignment: .firstTextBaseline, spacing: 10) {
                                Text(summaryLine)
                                    .font(Typography.annotation)
                                    .monospacedDigit()
                                    .foregroundStyle(DesignTokens.mutedInk)
                                if !endedJobs.isEmpty {
                                    Button {
                                        withAnimation(.easeOut(duration: 0.2)) {
                                            proxy.scrollTo("ended-jobs-section", anchor: .top)
                                        }
                                    } label: {
                                        Text(endedJumpLabel)
                                            .font(Typography.annotation)
                                            .monospacedDigit()
                                            .foregroundStyle(DesignTokens.interaction)
                                    }
                                    .buttonStyle(.plain)
                                    .help("跳转到今天结束的作业列表")
                                }
                            }
                            if !queuedJobs.isEmpty || !runningJobs.isEmpty {
                                // Each server starts its own queued jobs; this Mac only hears back.
                                Label(queueNotice, systemImage: "server.rack")
                                    .font(Typography.annotation)
                                    .foregroundStyle(DesignTokens.mutedInk)
                            }
                            LaneTimeline(store: store, now: context.date)
                            JobListSection(store: store, title: "运行中的作业", jobs: runningJobs, now: context.date)
                            JobListSection(store: store, title: "排队中", jobs: queuedJobs, now: context.date)
                            section("需要留意", leases: quiet)
                            section("运行中的任务", leases: running)
                            JobListSection(store: store, title: "今天结束的作业", jobs: endedJobs, now: context.date)
                                .id("ended-jobs-section")
                        }
                        .padding(.horizontal, 24)
                        .padding(.top, 20)
                        .padding(.bottom, 20)
                        .frame(maxWidth: .infinity, alignment: .leading)
                    }
                }
            }
            // The sidebar item and the page title already name this page; a
            // label here would collapse it into one leaf.
            .accessibilityElement(children: .contain)
        }
    }

    private var summaryLine: String {
        var parts: [String] = []
        if !ordered.isEmpty { parts.append("\(ordered.count) 个任务") }
        if !runningJobs.isEmpty { parts.append("\(runningJobs.count) 个作业在运行") }
        if !queuedJobs.isEmpty { parts.append("\(queuedJobs.count) 个排队") }
        parts.append("占用 \(heldCards) 张卡")
        return parts.joined(separator: " · ")
    }

    private var endedJumpLabel: String {
        let total = runningJobs.count + queuedJobs.count + endedJobs.count
        var parts: [String] = []
        if succeededTodayCount > 0 {
            let ratio = (!runningJobs.isEmpty || !queuedJobs.isEmpty) ? "（\(succeededTodayCount)/\(total)）" : ""
            parts.append("今日已完成 \(succeededTodayCount)\(ratio)")
        } else {
            parts.append("今日已结束 \(endedJobs.count)")
        }
        if failedTodayCount > 0 {
            parts.append("失败 \(failedTodayCount)")
        }
        return "· " + parts.joined(separator: " · ") + " ↓"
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
        Dictionary(grouping: cards, by: \.endpointID).keys.sorted().map { endpointID in
            let gpus = cards.filter { $0.endpointID == endpointID }.sorted { $0.index < $1.index }
            let address = store.snapshot.endpoint(id: endpointID)?.connectionAddress ?? endpointID
            return (endpointID, address, gpus)
        }
    }

    /// The server's line, not the task's: nothing measures a task's own share.
    private var serverTrend: UtilizationSeries? {
        servers.lazy.compactMap { store.utilizationTrends.servers[$0.id] }.first { $0.hasData }
    }

    private var stateWord: String {
        if isRunning { return CardVocabulary.label(forState: "RUNNING_MANAGED") }
        return lease.stateLabel == "使用中" ? CardVocabulary.label(forState: "HELD") : lease.stateLabel
    }

    private var stats: [(value: String, label: String)] {
        var answer = [(value: "\(lease.gpuCount)", label: "张卡")]
        if let held = secondsSince(lease.issuedAt) {
            answer.append((elapsedLabel(held), isRunning ? "已运行" : "已持有"))
        }
        if !isRunning {
            if let quiet = secondsSince(lease.lastProcessObservedAt) {
                answer.append((elapsedLabel(quiet), "没有进程"))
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
                    if let serverTrend {
                        VStack(alignment: .leading, spacing: 5) {
                            HStack(alignment: .firstTextBaseline) {
                                Text("所在服务器 · 近 1 小时")
                                    .font(Typography.annotation)
                                    .foregroundStyle(DesignTokens.mutedInk)
                                Spacer(minLength: 6)
                                Text(percentageLabel(serverTrend.latest))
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
                        .accessibilityValue(percentageLabel(serverTrend.latest))
                    }
                    Button(store.releasingLeaseIDs.contains(lease.id) ? "归还中" : "归还", action: release)
                        .buttonStyle(SecondaryActionButtonStyle())
                        .disabled(!store.allowsMutations || store.releasingLeaseIDs.contains(lease.id))
                        .help(store.allowsMutations ? (lease.allocations.contains { $0.releaseGranularity == "allocation" } ? "归还整个分配，提供方可能终止其中的程序" : "归还 GPU，并结束这个任务卡上的进程") : store.mutationUnavailableReason)
                        .fixedSize()
                }
                ForEach(lease.allocations.filter { $0.releaseGranularity == "allocation" }) { allocation in
                    AllocationFactsView(allocation: allocation)
                }
            }
        }
        .accessibilityElement(children: .contain)
    }

    private func release() {
        guard confirmLeaseRelease(lease, processes: store.snapshot.processesToStop(holding: lease)) else { return }
        store.releaseLease(lease) { _, _ in }
    }
}
