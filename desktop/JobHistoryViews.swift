import SwiftUI

/// Only rows from the selected query are interactive. A background refresh
/// of that same query keeps their identity, including any expanded details.
struct JobHistorySection: View {
    let snapshot: BrokerSnapshot
    @Binding var history: JobHistory
    let page: JobHistory.Page
    let canRefresh: Bool
    @Namespace private var selection

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 12) {
                Text("作业结果")
                    .font(Typography.sectionTitle)
                    .foregroundStyle(DesignTokens.ink)
                    .accessibilityAddTraits(.isHeader)
                    .fixedSize()
                Text("近 24 小时")
                    .font(Typography.annotation)
                    .foregroundStyle(DesignTokens.mutedInk)
                    .fixedSize()
                filters
                Spacer(minLength: 0)
                searchField
                if page.count(.all) > JobHistory.Page.size {
                    pager
                        .disabled(!history.matchesQuery)
                        .opacity(page.rows.isEmpty || !history.matchesQuery ? 0 : 1)
                }
            }
            .disabled(!canRefresh)
            if !history.failed || history.matchesQuery { table }
        }
    }

    private var table: some View {
        HomeCard(padding: 0) {
            VStack(spacing: 0) {
                HistoryColumns(job: nil)
                if page.rows.isEmpty {
                    Divider()
                    Text("没有符合条件的作业")
                        .font(Typography.body)
                        .foregroundStyle(DesignTokens.mutedInk)
                        .padding(18)
                }
                ForEach(page.rows) { job in
                    Divider().opacity(0.6)
                    HistoryRow(job: job, scope: job.scopeLabel(in: snapshot))
                }
            }
            // Keep the table's height during a page change. Collapsing the
            // rows between requests moves the search field under the pointer.
            .redacted(reason: history.matchesQuery ? [] : .placeholder)
            .disabled(!history.matchesQuery)
            .accessibilityHidden(!history.matchesQuery)
        }
    }

    private var filters: some View {
        HStack(spacing: 0) {
            ForEach(JobHistory.Filter.allCases, id: \.self) { item in
                FilterChip(
                    label: item.label, count: page.count(item), selected: history.query.filter == item,
                    selection: selection, unit: "个"
                ) {
                    history.query.filter = item
                }
                .help(item.hint)
            }
        }
        .padding(3)
        .background(
            DesignTokens.ink.opacity(DesignTokens.Alpha.hairline),
            in: RoundedRectangle(cornerRadius: DesignTokens.Radius.panel - 1, style: .continuous)
        )
    }

    private var searchField: some View {
        HStack(spacing: 6) {
            Image(systemName: "magnifyingglass").accessibilityHidden(true)
            TextField("搜索作业或项目", text: $history.query.search)
                .textFieldStyle(.plain)
                .font(Typography.body)
                .foregroundStyle(DesignTokens.ink)
                .accessibilityLabel("搜索作业或项目")
            if !history.query.search.isEmpty {
                Button("清除搜索", systemImage: "xmark.circle.fill") { history.query.search = "" }
                    .labelStyle(.iconOnly)
                    .buttonStyle(.plain)
            }
        }
        .font(Typography.annotation)
        .foregroundStyle(DesignTokens.mutedInk)
        .padding(.horizontal, 9)
        .frame(minWidth: 126, maxWidth: 220, minHeight: 30, maxHeight: 30)
        .overlay(RoundedRectangle(cornerRadius: DesignTokens.Radius.control).strokeBorder(DesignTokens.tileStrokeStrong))
    }

    private var pager: some View {
        HStack(spacing: 2) {
            Button("上一页", systemImage: "chevron.left") { history.query.number = page.number - 1 }
                .disabled(page.number == 1)
            Text("\(page.number) / \(page.pageCount)")
                .font(Typography.annotation)
                .monospacedDigit()
                .foregroundStyle(DesignTokens.mutedInk)
                .accessibilityLabel("第 \(page.number) 页，共 \(page.pageCount) 页")
            Button("下一页", systemImage: "chevron.right") { history.query.number = page.number + 1 }
                .disabled(page.number == page.pageCount)
        }
        .labelStyle(.iconOnly)
        .buttonStyle(IconActionButtonStyle())
        .fixedSize()
    }
}

private extension JobHistory.Filter {
    var label: String {
        switch self {
        case .all: "全部"
        case .succeeded: "已完成"
        case .failed: "失败"
        case .other: "其他"
        }
    }

    var hint: String {
        switch self {
        case .failed: "失败或失联的作业"
        case .other: "已取消、已跳过等其他结果"
        default: label
        }
    }
}

private struct HistoryRow: View {
    let job: JobRecord
    let scope: String
    @State private var expanded = false

    var body: some View {
        Button { expanded.toggle() } label: {
            HistoryColumns(job: job, expanded: expanded)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityValue(expanded ? "已展开" : "已折叠")
        .accessibilityHint("查看作业详情")
        .help("\(job.task) · \(scope)")
        if expanded {
            JobDetails(task: job.task, scope: scope, note: resultNote)
        }
    }

    // A server's diagnostic may contain arbitrary command output or paths.
    private var resultNote: String? {
        switch job.endReason {
        case "its server was deleted while unreachable":
            return "服务器失联后已被移除，无法确认作业是否停止。"
        case "its server no longer exists", "its server or server group no longer exists":
            return "原服务器或分组已移除。"
        case "the server restarted while it ran":
            return "作业运行时服务器重启了。"
        case "ServerPilot stopped while starting it":
            return "作业启动时 ServerPilot 已退出。"
        case "its process ended without leaving an exit code":
            return "作业已结束，但服务器没有记录运行结果。"
        case "cancelled before it started":
            return "作业开始前已取消。"
        case "stopped on request":
            return "作业已按要求停止。"
        default:
            if job.state == "skipped" { return "前置作业未成功，未启动此作业。" }
            if job.endReason?.hasPrefix("it could not be started:") == true { return "服务器未能启动此作业。" }
            if job.state == "failed", job.exitCode != nil { return "作业异常退出。" }
            return nil
        }
    }
}

/// Header and data share column widths, including the disclosure gutter.
private struct HistoryColumns: View {
    let job: JobRecord?
    var expanded = false

    private var elapsed: String {
        guard let start = job?.startedAt, let end = job?.endedAt else { return "—" }
        let seconds = max(0, Int(end.timeIntervalSince(start)))
        return seconds < 60 ? "\(seconds) 秒" : elapsedLabel(seconds)
    }

    var body: some View {
        HStack(spacing: 14) {
            Text(job?.task ?? "作业")
                .font(job == nil ? Typography.annotation : Typography.rowPrimary)
                .foregroundStyle(job == nil ? DesignTokens.mutedInk : DesignTokens.ink)
                .truncationMode(.middle)
                .frame(maxWidth: .infinity, alignment: .leading)
            Text(job?.projectID ?? "项目")
                .truncationMode(.middle)
                .frame(width: 170, alignment: .leading)
            Group {
                if let job { JobStatusLabel(job: job) } else { Text("结果") }
            }
            .frame(width: 90, alignment: .leading)
            Text(job == nil ? "耗时" : elapsed)
                .frame(width: 104, alignment: .trailing)
            Text(job == nil ? "结束时间" : job?.endedAt.map { clock($0) } ?? "—")
                .frame(width: 116, alignment: .trailing)
            Image(systemName: expanded ? "chevron.down" : "chevron.right")
                .frame(width: 12)
                .opacity(job == nil ? 0 : 1)
                .accessibilityHidden(true)
        }
        .font(Typography.annotation)
        .monospacedDigit()
        .lineLimit(1)
        .foregroundStyle(DesignTokens.mutedInk)
        .padding(.horizontal, 16)
        .frame(height: job == nil ? 34 : 38)
    }
}
