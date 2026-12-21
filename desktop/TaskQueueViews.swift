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

    private func subtitle(omitted: Int) -> String {
        let base = "过去 1 小时至未来 7 小时"
        return omitted > 0 ? "\(base) · 另有 \(omitted) 个排队作业见下方列表" : base
    }

    var body: some View {
        let jobs = store.snapshot.jobsByState
        let lanes = TaskLane.lanes(
            gpus: store.snapshot.gpus, leases: store.snapshot.leases, jobs: jobs.running + jobs.queued,
            now: now, horizon: Self.future
        )
        if !lanes.isEmpty {
            let shown = lanes.reduce(0) { count, lane in count + lane.blocks.lazy.filter { $0.kind == .queued }.count }
            VStack(alignment: .leading, spacing: 8) {
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    Text("时间线")
                        .font(Typography.sectionTitle)
                        .foregroundStyle(DesignTokens.ink)
                        .accessibilityAddTraits(.isHeader)
                    Text(subtitle(omitted: jobs.queued.count - shown))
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
        let busy = Set(lane.blocks.flatMap(\.gpuIDs)).count
        let waiting = lane.queuedCount
        let rows = lane.blocks.sorted { order($0) < order($1) }
        let bounds = lane.blocks.map(\.start).min().map { first in
            (first, lane.blocks.map { $0.end ?? max($0.start, now) }.max() ?? first)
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
                        Text(waiting > 0 ? "在用 \(busy)/\(lane.cardCount) · 排队 \(waiting) · \(model)" : "在用 \(busy)/\(lane.cardCount) · \(model)")
                            .font(Typography.annotation)
                            .monospacedDigit()
                            .foregroundStyle(DesignTokens.mutedInk)
                            .lineLimit(1)
                    }
                }
                .frame(height: Self.groupHeight)
                ForEach(rows) { block in
                    rowLabel(block)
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
        block.jobID.flatMap { store.snapshot.jobsByState.activeByID[$0] }
    }

    private func rowLabel(_ block: TaskLane.Block) -> some View {
        let record = job(block)
        let position = record?.position.map { "#\($0)" }
        let count = block.kind == .queued ? record?.gpuCountLabel : "\(block.gpuIDs.count) 张卡"
        return HStack(spacing: 6) {
            // A name is a name whatever the task's state: the dashed bar and
            // the note beside it say it is waiting.
            Text(block.title)
                .font(Typography.rowPrimary)
                .foregroundStyle(DesignTokens.ink)
                .lineLimit(1)
                .truncationMode(.middle)
            Text([position, count].compactMap { $0 }.joined(separator: " · "))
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
            if let job = job(block), job.isOverdue(at: now) { return "超出预计时长" }
            if let progress { return progressText(progress, estimated: job(block)?.reportedProgress == nil) }
            if block.end == nil { return "结束时间待定" }
            return nil
        case .queued:
            return "预计 \(clock(block.start)) 开始"
        case .task:
            return block.end == nil ? "结束时间待定" : nil
        }
    }

    private func tooltip(_ block: TaskLane.Block) -> String {
        guard let job = job(block) else {
            return block.end.map { "\(block.title) · 预计 \(clock($0)) 结束" } ?? "\(block.title) · 结束时间待定"
        }
        var lines = [job.task, job.stateLabel, job.gpuCountLabel]
        if let label = job.progressLabel {
            lines.append("进度 \(label)")
        } else if let pct = job.progress(at: now) {
            lines.append("进度 \(progressText(pct, estimated: job.reportedProgress == nil))")
        }
        if job.isQueued, let start = job.expectedStart {
            lines.append("预计 \(clock(start)) 开始")
        }
        if let end = block.end {
            lines.append("预计 \(clock(end)) 结束")
        } else if job.isRunning {
            lines.append(job.isOverdue(at: now) ? "超出预计时长" : "结束时间待定")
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
                    LazyVStack(spacing: 0) {
                        ForEach(jobs) { job in
                            JobRow(store: store, job: job, now: now)
                                .overlay(alignment: .top) {
                                    if job.id != jobs.first?.id { Divider().opacity(0.6) }
                                }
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

    /// The next scheduled event, or elapsed time for a running job.
    private var timing: String {
        if job.isQueued {
            if !job.waitingFor.isEmpty { return "等待 \(job.waitingFor.joined(separator: "、")) 完成" + attemptNote }
            guard let start = job.expectedStart, start > now else { return "开始时间待定" + attemptNote }
            return "预计 \(clock(start)) 开始" + attemptNote
        }
        if job.state == "stopping" { return "等待服务器确认" }
        if job.isRunning, let startedAt = job.startedAt {
            let ran = elapsedLabel(Int(now.timeIntervalSince(startedAt)))
            let prefix = job.progressLabel.map { "\($0) · " } ?? ""
            guard let declared = job.durationSeconds else { return "\(prefix)已运行 \(ran) · 未声明时长" + attemptNote }
            if job.isOverdue(at: now) { return "\(prefix)已运行 \(ran) · 超出声明的 \(durationLabel(declared))" + attemptNote }
            return "\(prefix)已运行 \(ran) / \(durationLabel(declared))" + attemptNote
        }
        return "等待启动" + attemptNote
    }

    /// A rerun says which run it is; a first run says nothing.
    private var attemptNote: String {
        job.attempt > 1 ? " · 第 \(job.attempt) 次" : ""
    }

    var body: some View {
        let cancelling = store.cancellingJobIDs.contains(job.id) || job.state == "stopping"
        let action = job.isQueued || (job.state == "stopping" && job.startedAt == nil) ? "取消" : "停止"
        let detail = timing
        HStack(alignment: .center, spacing: 16) {
            VStack(alignment: .leading, spacing: 3) {
                Text(job.task)
                    .font(Typography.rowPrimary)
                    .foregroundStyle(DesignTokens.ink)
                    .lineLimit(1)
                    .help(job.command)
                Text("\(job.projectID) · \(job.serverLabel(in: store.snapshot)) · \(job.gpuCountLabel)")
                    .font(Typography.annotation)
                    .foregroundStyle(DesignTokens.mutedInk)
                    .lineLimit(1)
                    .truncationMode(.middle)
            }
            .frame(minWidth: 140, maxWidth: .infinity, alignment: .leading)
            JobStatusLabel(job: job)
                .frame(width: 86, alignment: .leading)
            if job.isRunning {
                ZStack {
                    if let progress = job.progress(at: now) {
                        ProgressBattery(fraction: progress, estimated: job.reportedProgress == nil)
                    }
                }
                .frame(width: 160)
            }
            Text(detail)
                .font(Typography.annotation)
                .monospacedDigit()
                .foregroundStyle(DesignTokens.mutedInk)
                .lineLimit(1)
                .frame(width: 230, alignment: .leading)
                .help([detail, job.endReason, job.logPath.map { "日志  \($0)" }].compactMap { $0 }.joined(separator: "\n"))
            Button(cancelling ? "\(action)中" : action, action: cancel)
                .buttonStyle(SecondaryActionButtonStyle())
                .disabled(!store.allowsMutations || cancelling)
                .help(store.allowsMutations ? (job.isQueued ? "取消作业。如果已经启动，将停止其进程。" : "停止作业并归还它的卡") : store.mutationUnavailableReason)
                .frame(width: 64)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 9)
        .accessibilityElement(children: .combine)
    }

    private func cancel() {
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = job.isQueued ? "取消作业「\(job.task)」？" : "停止作业「\(job.task)」？"
        let scope = "\(job.projectID) · \(job.serverLabel(in: store.snapshot))"
        let warning = job.isQueued ? "服务器可能已启动这个作业。如果已启动，取消会停止它的进程。" : "停止后将归还这个作业的卡。"
        alert.informativeText = "\(scope)\n\n\(warning)\n服务器会向作业进程组发送 SIGTERM，10 秒后强制结束仍在运行的进程。"
        alert.addButton(withTitle: "返回").keyEquivalent = "\r"
        alert.addButton(withTitle: job.isQueued ? "取消作业" : "停止作业").hasDestructiveAction = true
        guard alert.runModal() == .alertSecondButtonReturn else { return }
        store.cancelJob(job) { _, _ in }
    }
}

private func progressText(_ fraction: Double, estimated: Bool) -> String {
    (estimated ? "约 " : "") + "\(Int((fraction * 100).rounded()))%"
}

/// A job's progress as a short bar, with the share written beside it.
private struct ProgressBattery: View {
    let fraction: Double
    let estimated: Bool

    var body: some View {
        let label = progressText(fraction, estimated: estimated)
        HStack(spacing: 8) {
            GeometryReader { geometry in
                ZStack(alignment: .leading) {
                    Capsule().fill(DesignTokens.mutedInk.opacity(0.12))
                    Capsule()
                        .fill(DesignTokens.interaction)
                        .frame(width: max(geometry.size.width * fraction, fraction > 0 ? 4 : 0))
                }
            }
            .frame(height: 8)
            Text(label)
                .font(Typography.annotation)
                .monospacedDigit()
                .foregroundStyle(DesignTokens.mutedInk)
                .frame(width: 54, alignment: .trailing)
        }
        .help(estimated ? "按已运行时间和预计时长估算" : "作业上报的进度")
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(estimated ? "预计进度" : "进度")
        .accessibilityValue(label)
    }
}

extension JobRecord {
    func serverLabel(in snapshot: BrokerSnapshot) -> String {
        if let serverID {
            return snapshot.endpoint(id: serverID)?.connectionAddress ?? serverID
        }
        let assignment = hasEnded ? "未分配" : "待分配"
        guard let serverGroupID else { return assignment }
        let name = snapshot.serverGroup(id: serverGroupID)?.displayName ?? serverGroupID
        return "\(name) · \(assignment)"
    }
}

struct JobStatusLabel: View {
    let job: JobRecord

    var body: some View {
        let failed = JobHistory.Filter(state: job.state) == .failed
        let tint = failed ? DesignTokens.danger : DesignTokens.mutedInk
        HStack(spacing: 6) {
            Circle()
                .fill(job.isRunning ? DesignTokens.loadBlue : tint.opacity(job.isQueued ? 0.5 : 1))
                .frame(width: 7, height: 7)
                .accessibilityHidden(true)
            Text(job.stateLabel)
                .font(Typography.annotation)
                .foregroundStyle(tint)
        }
    }
}

func clock(_ date: Date, hourOnly: Bool = false) -> String {
    let time = Date.FormatStyle().locale(Locale(identifier: "zh_CN"))
        .hour(.twoDigits(amPM: .omitted)).minute(.twoDigits)
    if hourOnly || Calendar.current.isDateInToday(date) { return date.formatted(time) }
    return date.formatted(time.month(.defaultDigits).day(.defaultDigits))
}
