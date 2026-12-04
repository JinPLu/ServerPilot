import SwiftUI

/// Every server's work over time, laid out like a Gantt chart: one group per
/// server, one row per task, bars along a shared clock.
///
/// A group's colour is a chart colour, never a status colour, so a bar says
/// "this server", not "fine" or "full". Running queued jobs fill solid up to
/// now and pale after it; waiting jobs are dashed outlines where the plan puts
/// them. The ring beside each server is its cards, one segment each, filled
/// for the cards in use: the time capacity Nautilus draws, as cards.
struct LaneTimeline: View {
    @ObservedObject var store: BrokerStore
    let now: Date

    static let past: TimeInterval = 3_600
    static let future: TimeInterval = 7 * 3_600
    private static let labelWidth: CGFloat = 250
    private static let groupHeight: CGFloat = 40
    private static let rowHeight: CGFloat = 28
    private static let barHeight: CGFloat = 14

    private var start: Date { now.addingTimeInterval(-Self.past) }
    private var span: TimeInterval { Self.past + Self.future }

    private var lanes: [TaskLane] {
        TaskLane.lanes(
            gpus: store.snapshot.gpus, leases: store.snapshot.leases, jobs: store.snapshot.jobs,
            now: now, horizon: Self.future
        )
    }

    private var unscheduledQueuedCount: Int {
        store.snapshot.jobs.filter { $0.isQueued && $0.expectedStart == nil }.count
    }

    private var subtitle: String {
        let base = "按服务器排开，过去 1 小时到未来 7 小时"
        guard unscheduledQueuedCount > 0 else { return base }
        return "\(base) · 另有 \(unscheduledQueuedCount) 个排队作业未声明前置时长，见下方列表"
    }

    var body: some View {
        if !lanes.isEmpty {
            VStack(alignment: .leading, spacing: 8) {
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    Text("线路")
                        .font(Typography.sectionTitle)
                        .foregroundStyle(DesignTokens.ink)
                        .accessibilityAddTraits(.isHeader)
                    Text(subtitle)
                        .font(Typography.annotation)
                        .foregroundStyle(DesignTokens.mutedInk)
                        .lineLimit(1)
                        .truncationMode(.tail)
                    Spacer()
                    legend
                }
                HomeCard(padding: 0) {
                    VStack(alignment: .leading, spacing: 0) {
                        scale
                        Divider().opacity(0.5)
                        ForEach(Array(lanes.enumerated()), id: \.element.id) { index, lane in
                            if index > 0 {
                                Divider().opacity(0.5)
                            }
                            group(lane, color: DesignTokens.chartSeries[index % DesignTokens.chartSeries.count])
                        }
                    }
                    .padding(.bottom, 6)
                }
            }
            .accessibilityElement(children: .contain)
        }
    }

    private var legend: some View {
        HStack(spacing: 14) {
            legendBar("运行中", style: .running)
            legendBar("等待中", style: .queued)
            legendBar("其他任务", style: .task)
        }
        .font(Typography.annotation)
        .foregroundStyle(DesignTokens.mutedInk)
    }

    private func legendBar(_ label: String, style: TaskLane.Kind) -> some View {
        HStack(spacing: 6) {
            Bar(kind: style, color: DesignTokens.mutedInk, done: style == .running ? 0.6 : nil, openEnded: false, clippedRight: false)
                .frame(width: 26, height: 9)
            Text(label)
        }
    }

    // MARK: Clock

    /// The whole hours inside the window, where the grid lines fall.
    private var hours: [Date] {
        let calendar = Calendar.current
        guard let first = calendar.nextDate(after: start, matching: DateComponents(minute: 0, second: 0), matchingPolicy: .nextTime) else { return [] }
        return (0..<Int(span / 3_600)).map { first.addingTimeInterval(Double($0) * 3_600) }.filter { $0 < start.addingTimeInterval(span) }
    }

    private var scale: some View {
        HStack(spacing: 0) {
            Text("服务器 · 任务")
                .font(Typography.annotation)
                .foregroundStyle(DesignTokens.mutedInk)
                .padding(.leading, 16)
                .frame(width: Self.labelWidth, alignment: .leading)
            GeometryReader { geometry in
                ZStack(alignment: .topLeading) {
                    ForEach(hours, id: \.self) { hour in
                        // The label at now replaces the hour it would cover.
                        if abs(hour.timeIntervalSince(now)) > 2_700 {
                            Text(clock(hour, hourOnly: true))
                                .font(Typography.annotation)
                                .monospacedDigit()
                                .foregroundStyle(DesignTokens.mutedInk)
                                .fixedSize()
                                .position(x: x(for: hour, width: geometry.size.width), y: 15)
                        }
                    }
                    Text("现在 \(clock(now))")
                        .font(Typography.annotation)
                        .monospacedDigit()
                        .foregroundStyle(DesignTokens.onInteraction)
                        .padding(.horizontal, 7)
                        .padding(.vertical, 2)
                        .background(Capsule().fill(DesignTokens.interaction))
                        .fixedSize()
                        .position(x: x(for: now, width: geometry.size.width), y: 15)
                }
            }
            .padding(.trailing, 20)
        }
        .frame(height: 30)
        .accessibilityHidden(true)
    }

    /// The hour lines and the line at now, behind every row of a group.
    private func grid(width: CGFloat) -> some View {
        ZStack(alignment: .topLeading) {
            ForEach(hours, id: \.self) { hour in
                Rectangle()
                    .fill(DesignTokens.mutedInk.opacity(0.10))
                    .frame(width: 0.5)
                    .offset(x: x(for: hour, width: width))
            }
            Rectangle()
                .fill(DesignTokens.interaction)
                .frame(width: 1.5)
                .offset(x: x(for: now, width: width) - 0.75)
        }
    }

    // MARK: A server and its tasks

    private func group(_ lane: TaskLane, color: Color) -> some View {
        let cards = store.snapshot.gpus.filter { $0.endpointID == lane.id }
        let model = cards.first.map { shortModel($0.name, vramMiB: $0.totalVRAMMiB) } ?? "GPU"
        let address = store.snapshot.endpoint(id: lane.id)?.connectionAddress ?? lane.id
        let busy = Set(lane.blocks.filter { $0.kind != .queued && $0.start <= now }.flatMap(\.rows)).count
        let waiting = lane.blocks.filter { $0.kind == .queued }.count
        let rows = lane.blocks.sorted { order($0) < order($1) }
        let bounds = lane.blocks.map(\.start).min().map { first in
            (first, lane.blocks.map { $0.end ?? now }.max() ?? first)
        }
        return HStack(alignment: .top, spacing: 0) {
            VStack(alignment: .leading, spacing: 0) {
                HStack(spacing: 10) {
                    CardRing(total: lane.cardCount, busy: busy, color: color)
                        .frame(width: 26, height: 26)
                    VStack(alignment: .leading, spacing: 1) {
                        Text(address)
                            .font(Typography.rowPrimary)
                            .foregroundStyle(DesignTokens.ink)
                            .lineLimit(1)
                            .truncationMode(.middle)
                            .help(address)
                        Text(waiting > 0 ? "\(model) × \(lane.cardCount) · 在用 \(busy) · 排队 \(waiting)" : "\(model) × \(lane.cardCount) · 在用 \(busy)")
                            .font(Typography.annotation)
                            .monospacedDigit()
                            .foregroundStyle(DesignTokens.mutedInk)
                            .lineLimit(1)
                    }
                }
                .frame(height: Self.groupHeight)
                ForEach(rows) { block in
                    rowLabel(block, color: color)
                        .frame(height: Self.rowHeight)
                }
            }
            .padding(.leading, 16)
            .frame(width: Self.labelWidth, alignment: .leading)
            GeometryReader { geometry in
                let width = geometry.size.width
                ZStack(alignment: .topLeading) {
                    grid(width: width)
                    if let bounds {
                        // The group's span, as monday draws a group: a thin
                        // line from its first start to its last end.
                        Capsule()
                            .fill(color.opacity(0.55))
                            .frame(width: max(x(for: bounds.1, width: width) - x(for: bounds.0, width: width), 4), height: 3)
                            .offset(x: x(for: bounds.0, width: width), y: Self.groupHeight / 2 - 1.5)
                    }
                    ForEach(Array(rows.enumerated()), id: \.element.id) { index, block in
                        bar(block, color: color, width: width)
                            .offset(y: Self.groupHeight + CGFloat(index) * Self.rowHeight + (Self.rowHeight - Self.barHeight) / 2)
                    }
                }
            }
            .padding(.trailing, 20)
        }
        .frame(height: Self.groupHeight + CGFloat(rows.count) * Self.rowHeight)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("\(address)，\(lane.cardCount) 张卡，\(busy) 张在用，排队 \(waiting) 个")
    }

    private func order(_ block: TaskLane.Block) -> (Int, Date) {
        (block.kind == .queued ? 1 : 0, block.start)
    }

    private func job(_ block: TaskLane.Block) -> JobRecord? {
        block.jobID.flatMap { id in store.snapshot.jobs.first { $0.id == id } }
    }

    private func rowLabel(_ block: TaskLane.Block, color: Color) -> some View {
        let record = job(block)
        let queued = record.flatMap { job in
            job.waitingFor.isEmpty ? job.position.map { "排队 #\($0)" } : "等 \(job.waitingFor.joined(separator: "、"))"
        }
        return HStack(spacing: 6) {
            // A name is a name whatever the task's state: the dashed bar and
            // the note beside it say it is waiting.
            Text(block.title)
                .font(Typography.rowPrimary)
                .foregroundStyle(DesignTokens.ink)
                .lineLimit(1)
                .truncationMode(.middle)
            Text([queued, "\(block.rows.count) 卡"].compactMap { $0 }.joined(separator: " · "))
                .font(Typography.annotation)
                .monospacedDigit()
                .foregroundStyle(DesignTokens.mutedInk)
                .fixedSize()
        }
        .padding(.leading, 36)
        .help(tooltip(block))
    }

    @ViewBuilder
    private func bar(_ block: TaskLane.Block, color: Color, width: CGFloat) -> some View {
        let windowEnd = start.addingTimeInterval(span)
        let nowX = x(for: now, width: width)
        let left = x(for: max(block.start, start), width: width)
        let isOpenEnded = block.end == nil
        let clippedRight = (block.end ?? now) > windowEnd
        let openTail: CGFloat = isOpenEnded ? min(34, max(width - nowX, 0)) : 0
        let right: CGFloat = isOpenEnded
            ? min(max(nowX, left + 6) + openTail, width)
            : x(for: min(block.end ?? windowEnd, windowEnd), width: width)
        let length = max(right - left, 6)
        let progress = job(block)?.progress(at: now)
        let done: Double? = block.kind == .running
            ? Double(min(max((nowX - left) / length, 0), 1))
            : nil
        ZStack(alignment: .leading) {
            Bar(kind: block.kind, color: color, done: done, openEnded: isOpenEnded, clippedRight: clippedRight)
                .frame(width: length, height: Self.barHeight)
                .help(tooltip(block))
                .offset(x: left)
            if let caption = caption(block, progress: progress) {
                // After the bar where the text fits, before it where it does
                // not, and only in the tooltip when neither side has room:
                // a caption never runs past the chart's edge.
                ViewThatFits(in: .horizontal) {
                    HStack(spacing: 0) {
                        Color.clear.frame(width: left + length + 6)
                        captionText(caption, block: block)
                        Spacer(minLength: 0)
                    }
                    HStack(spacing: 0) {
                        Spacer(minLength: 0)
                        captionText(caption, block: block)
                        Color.clear.frame(width: max(width - left, 0) + 6)
                    }
                    Color.clear.frame(width: 0)
                }
                .frame(width: width, height: Self.barHeight)
            }
        }
        .frame(width: width, height: Self.barHeight, alignment: .leading)
    }

    private func captionText(_ caption: String, block: TaskLane.Block) -> some View {
        Text(caption)
            .font(Typography.annotation)
            .monospacedDigit()
            .foregroundStyle(DesignTokens.mutedInk)
            .lineLimit(1)
            .fixedSize()
            .help(tooltip(block))
    }

    private func caption(_ block: TaskLane.Block, progress: Double?) -> String? {
        switch block.kind {
        case .running:
            if let job = job(block), job.isOverdue(at: now) { return "超时" }
            if let progress { return "\(Int((progress * 100).rounded()))%" }
            if block.end == nil { return "未声明时长" }
            return nil
        case .queued:
            return job(block)?.expectedStart.map { "\(clock($0)) 开始" }
        case .task:
            return block.end == nil ? "未声明时长" : nil
        }
    }

    private func tooltip(_ block: TaskLane.Block) -> String {
        guard let job = job(block) else {
            return block.end.map { "\(block.title) · 预计 \(clock($0)) 结束" } ?? "\(block.title) · 未声明时长"
        }
        var lines = [job.task, job.stateLabel, job.gpuCountLabel]
        if let label = job.progressLabel {
            lines.append("进度 \(label)")
        } else if let pct = job.progress(at: now) {
            lines.append("进度 \(Int((pct * 100).rounded()))%")
        }
        if job.isQueued, let start = job.expectedStart {
            lines.append("预计 \(clock(start)) 开始")
        }
        if let end = job.expectedEnd {
            lines.append("预计 \(clock(end)) 结束")
        } else if job.isRunning {
            lines.append("未声明时长")
        }
        return lines.joined(separator: " · ")
    }

    private func x(for date: Date, width: CGFloat) -> CGFloat {
        CGFloat(min(max(date.timeIntervalSince(start) / span, 0), 1)) * width
    }

    /// "NVIDIA A100-SXM4-80GB" as "A100 80G": the family and the memory are
    /// what tell two servers apart.
    private func shortModel(_ name: String, vramMiB: Int) -> String {
        let family = name.replacingOccurrences(of: "NVIDIA ", with: "").replacingOccurrences(of: "GeForce ", with: "")
            .split(separator: "-").first.map(String.init) ?? name
        return vramMiB > 0 ? "\(family) \(Int((Double(vramMiB) / 1024).rounded()))G" : family
    }
}

/// One Gantt bar. A running job is solid up to now and pale after; an
/// open-ended job (no declared duration) finishes with a short fading dashed
/// tail right past now instead of filling the future horizon.
private struct Bar: View {
    let kind: TaskLane.Kind
    let color: Color
    let done: Double?
    let openEnded: Bool
    let clippedRight: Bool

    var body: some View {
        GeometryReader { geometry in
            let trailing = (openEnded || clippedRight) ? 2 : geometry.size.height / 2
            let shape = UnevenRoundedRectangle(
                topLeadingRadius: geometry.size.height / 2, bottomLeadingRadius: geometry.size.height / 2,
                bottomTrailingRadius: trailing, topTrailingRadius: trailing
            )
            ZStack(alignment: .leading) {
                switch kind {
                case .task:
                    if openEnded {
                        let solidWidth = max(geometry.size.width - 34, 6)
                        shape.fill(color.opacity(0.42))
                            .mask(alignment: .leading) { Rectangle().frame(width: solidWidth) }
                        openTail(width: geometry.size.width - solidWidth, height: geometry.size.height, opacity: 0.42)
                            .offset(x: solidWidth)
                    } else {
                        shape.fill(color.opacity(0.42))
                    }
                case .running:
                    if openEnded {
                        let solidWidth = geometry.size.width * (done ?? 0)
                        shape.fill(color)
                            .mask(alignment: .leading) { Rectangle().frame(width: solidWidth) }
                        openTail(width: max(geometry.size.width - solidWidth, 0), height: geometry.size.height, opacity: 0.72)
                            .offset(x: solidWidth)
                    } else {
                        shape.fill(color.opacity(0.22))
                        shape.fill(color)
                            .mask(alignment: .leading) {
                                Rectangle().frame(width: geometry.size.width * (done ?? 0))
                            }
                    }
                case .queued:
                    shape.fill(color.opacity(0.08))
                    shape.stroke(color.opacity(0.8), style: StrokeStyle(lineWidth: 1, dash: [4, 3]))
                }
            }
        }
    }

    @ViewBuilder
    private func openTail(width: CGFloat, height: CGFloat, opacity: Double) -> some View {
        if width > 1 {
            let tailShape = UnevenRoundedRectangle(
                topLeadingRadius: 0, bottomLeadingRadius: 0,
                bottomTrailingRadius: 3, topTrailingRadius: 3
            )
            ZStack {
                tailShape.fill(
                    LinearGradient(
                        colors: [color.opacity(opacity * 0.35), color.opacity(0)],
                        startPoint: .leading, endPoint: .trailing
                    )
                )
                tailShape.stroke(
                    LinearGradient(
                        colors: [color.opacity(opacity), color.opacity(0)],
                        startPoint: .leading, endPoint: .trailing
                    ),
                    style: StrokeStyle(lineWidth: 1, dash: [4, 3])
                )
            }
            .frame(width: width, height: height)
        }
    }
}

/// A server's cards as a ring of segments, filled for each card in use.
struct CardRing: View {
    let total: Int
    let busy: Int
    let color: Color

    var body: some View {
        let count = max(total, 1)
        let gap = count > 1 ? 0.012 : 0
        ZStack {
            ForEach(0..<count, id: \.self) { index in
                Circle()
                    .trim(from: Double(index) / Double(count) + gap / 2, to: Double(index + 1) / Double(count) - gap / 2)
                    .stroke(index < busy ? color : DesignTokens.mutedInk.opacity(0.18), style: StrokeStyle(lineWidth: 3.5, lineCap: .butt))
                    .rotationEffect(.degrees(-90))
            }
            Text("\(busy)")
                .font(Typography.annotation)
                .monospacedDigit()
                .foregroundStyle(DesignTokens.ink)
        }
        .padding(2)
        .accessibilityHidden(true)
    }
}

/// The queue as a list: one row per job, its state, how far it is, and what is next.
struct JobListSection: View {
    @ObservedObject var store: BrokerStore
    let title: String
    let jobs: [JobRecord]
    let now: Date

    var body: some View {
        if !jobs.isEmpty {
            VStack(alignment: .leading, spacing: 8) {
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    Text(title)
                        .font(Typography.sectionTitle)
                        .foregroundStyle(DesignTokens.ink)
                        .accessibilityAddTraits(.isHeader)
                    Text("\(jobs.count)")
                        .font(Typography.annotation)
                        .monospacedDigit()
                        .foregroundStyle(DesignTokens.mutedInk)
                }
                HomeCard(padding: 0) {
                    VStack(spacing: 0) {
                        ForEach(Array(jobs.enumerated()), id: \.element.id) { index, job in
                            if index > 0 {
                                Divider().opacity(0.6)
                            }
                            JobRow(store: store, job: job, now: now)
                        }
                    }
                }
            }
        }
    }
}

private struct JobRow: View {
    @ObservedObject var store: BrokerStore
    let job: JobRecord
    let now: Date

    private var server: String {
        if let id = job.serverID {
            return store.snapshot.endpoint(id: id)?.connectionAddress ?? id
        }
        if let groupID = job.serverGroupID {
            let groupName = store.snapshot.serverGroup(id: groupID)?.displayName ?? groupID
            return "\(groupName) · 待分配"
        }
        return "待分配"
    }

    /// Status is a coloured dot beside neutral words: blue runs, red failed.
    private var dotColor: Color {
        switch job.state {
        case "running", "starting", "stopping": return DesignTokens.loadBlue
        case "failed", "lost": return DesignTokens.danger
        case "queued": return DesignTokens.mutedInk.opacity(0.5)
        default: return DesignTokens.mutedInk
        }
    }

    /// The one line that says what happens next, or how it ended.
    private var timing: String {
        if job.isQueued {
            if !job.waitingFor.isEmpty { return "等待 \(job.waitingFor.joined(separator: "、")) 完成" + attemptNote }
            guard let start = job.expectedStart else { return "开始时间未知：前面的任务没有声明时长" }
            return (start <= now ? "即将开始" : "预计 \(clock(start)) 开始") + attemptNote
        }
        if job.isRunning, let startedAt = job.startedAt {
            let ran = elapsedLabel(Int(now.timeIntervalSince(startedAt)))
            let prefix = job.progressLabel.map { "\($0) · " } ?? ""
            guard let declared = job.durationSeconds else { return "\(prefix)已运行 \(ran) · 未声明时长" + attemptNote }
            if job.isOverdue(at: now) { return "\(prefix)已运行 \(ran) · 超出声明的 \(durationLabel(declared))" + attemptNote }
            return "\(prefix)已运行 \(ran) / \(durationLabel(declared))" + attemptNote
        }
        var endedParts: [String] = []
        if let startedAt = job.startedAt, let endedAt = job.endedAt {
            endedParts.append("耗时 \(elapsedLabel(max(Int(endedAt.timeIntervalSince(startedAt)), 0)))")
        }
        if let code = job.exitCode {
            endedParts.append(code == 0 ? "退出码 0" : "退出码 \(code)")
        } else if let reason = job.endReason, !reason.isEmpty {
            endedParts.append(reason)
        }
        return endedParts.joined(separator: " · ")
    }

    /// A rerun says which run it is; a first run says nothing.
    private var attemptNote: String {
        job.attempt > 1 ? " · 第 \(job.attempt) 次" : ""
    }

    var body: some View {
        HStack(alignment: .center, spacing: 16) {
            VStack(alignment: .leading, spacing: 3) {
                Text(job.task)
                    .font(Typography.rowPrimary)
                    .foregroundStyle(DesignTokens.ink)
                    .lineLimit(1)
                    .help(job.command)
                Text("\(job.projectID) · \(server) · \(job.gpuCountLabel)")
                    .font(Typography.annotation)
                    .foregroundStyle(DesignTokens.mutedInk)
                    .lineLimit(1)
                    .truncationMode(.middle)
            }
            .frame(minWidth: 180, maxWidth: .infinity, alignment: .leading)
            HStack(spacing: 6) {
                Circle()
                    .fill(dotColor)
                    .frame(width: 7, height: 7)
                    .accessibilityHidden(true)
                Text(job.stateLabel)
                    .font(Typography.annotation)
                    .foregroundStyle(job.state == "failed" || job.state == "lost" ? DesignTokens.danger : DesignTokens.mutedInk)
            }
            .frame(width: 86, alignment: .leading)
            ProgressBattery(fraction: job.progress(at: now), finished: job.hasEnded, failed: ["failed", "lost"].contains(job.state))
                .frame(width: 160)
            Text(timing)
                .font(Typography.annotation)
                .monospacedDigit()
                .foregroundStyle(DesignTokens.mutedInk)
                .lineLimit(1)
                .frame(width: 230, alignment: .leading)
                .help(job.endReason ?? job.logPath.map { "日志：\($0)" } ?? timing)
            if !job.hasEnded {
                Button(store.cancellingJobIDs.contains(job.id) || job.state == "stopping" ? "停止中" : job.isQueued ? "取消" : "停止", action: cancel)
                    .buttonStyle(SecondaryActionButtonStyle())
                    .disabled(!store.allowsMutations || store.cancellingJobIDs.contains(job.id) || job.state == "stopping")
                    .help(store.allowsMutations ? (job.isQueued ? "从队列中取消" : "结束这个作业的进程并归还它的卡") : store.mutationUnavailableReason)
                    .frame(width: 64)
            } else {
                Color.clear.frame(width: 64, height: 1)
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 9)
        .accessibilityElement(children: .combine)
    }

    private func cancel() {
        if job.isRunning {
            let alert = NSAlert()
            alert.messageText = "停止 \(job.task)？"
            alert.informativeText = "ServerPilot 会向它的进程组发送 SIGTERM，10 秒后仍在运行的发送 SIGKILL，然后归还它的卡。"
            alert.addButton(withTitle: "停止")
            alert.addButton(withTitle: "取消")
            guard alert.runModal() == .alertFirstButtonReturn else { return }
        }
        store.cancelJob(job) { _, _ in }
    }
}

/// A job's progress as a short bar, with the share written beside it.
struct ProgressBattery: View {
    let fraction: Double?
    let finished: Bool
    let failed: Bool

    var body: some View {
        HStack(spacing: 8) {
            GeometryReader { geometry in
                ZStack(alignment: .leading) {
                    Capsule().fill(DesignTokens.mutedInk.opacity(0.12))
                    if let fraction {
                        Capsule()
                            .fill(failed ? DesignTokens.danger : finished ? DesignTokens.mutedInk.opacity(0.45) : DesignTokens.interaction)
                            .frame(width: max(geometry.size.width * fraction, fraction > 0 ? 4 : 0))
                    }
                }
            }
            .frame(height: 8)
            Text(fraction.map { "\(Int(($0 * 100).rounded()))%" } ?? "—")
                .font(Typography.annotation)
                .monospacedDigit()
                .foregroundStyle(DesignTokens.mutedInk)
                .frame(width: 36, alignment: .trailing)
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("进度")
        .accessibilityValue(fraction.map { "\(Int(($0 * 100).rounded()))%" } ?? "未知")
    }
}

func clock(_ date: Date, hourOnly: Bool = false) -> String {
    let formatter = DateFormatter()
    formatter.locale = Locale(identifier: "zh_CN")
    formatter.dateFormat = hourOnly ? "HH:00" : Calendar.current.isDateInToday(date) ? "HH:mm" : "M 月 d 日 HH:mm"
    return formatter.string(from: date)
}
