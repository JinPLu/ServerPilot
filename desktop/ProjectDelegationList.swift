import AppKit
import SwiftUI

struct ProjectDelegationList: View {
    @ObservedObject var store: BrokerStore
    @State private var projects: [ProjectDelegation]?
    @State private var submitting = false
    @State private var error: String?
    @State private var result: String?
    @State private var retry = 0

    private struct Refresh: Equatable {
        let snapshot: Date?
        let retry: Int
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            if let projects, !projects.isEmpty {
                ForEach(projects) { project in
                    if project.id != projects.first?.id { Divider() }
                    row(project)
                }
            } else if projects == nil && error == nil {
                ProgressView("正在读取…").controlSize(.small)
            } else if error == nil && result == nil {
                Text("当前没有生效中的委托。").foregroundStyle(DesignTokens.mutedInk)
            }
            if let error {
                HStack {
                    InlineValidation(message: error).fixedSize(horizontal: false, vertical: true)
                    Spacer()
                    Button("重新读取") {
                        self.error = nil
                        result = nil
                        projects = nil
                        retry += 1
                    }
                    .buttonStyle(SecondaryActionButtonStyle())
                }
            } else if let result {
                Text(result).foregroundStyle(DesignTokens.success)
                    .task {
                        do { try await Task.sleep(for: .seconds(4)) } catch { return }
                        self.result = nil
                    }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .disabled(submitting)
        .task(id: Refresh(snapshot: store.lastUpdated, retry: retry)) {
            guard error == nil, !submitting else { return }
            await load()
        }
    }

    private func row(_ project: ProjectDelegation) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                Text(project.id).font(Typography.rowPrimary).textSelection(.enabled)
                Spacer()
                if let limit = project.maxGPUs, project.status == .active {
                    Text("\(project.usedGPUs) / \(limit) 张卡")
                        .monospacedDigit().fixedSize()
                        .help("已用卡数（含队列预留） / 并发上限")
                    Button("撤销委托…") { revoke(project) }
                        .buttonStyle(SecondaryActionButtonStyle())
                        .fixedSize()
                        .disabled(!store.allowsMutations || error != nil)
                } else {
                    Text(project.status == .expired ? "已过期" : "已撤销")
                }
            }
            if project.status == .active {
                let names = project.groups.isEmpty ? "无可用组" : project.groups.joined(separator: "、")
                let mode = project.allowQueue ? "允许托管" : "仅即时任务"
                let expiry = project.expiresAt.map { $0.formatted(.dateTime.year().month().day().hour().minute()) + " 到期" } ?? "长期有效"
                Text("\(names) · \(mode) · \(expiry)").foregroundStyle(DesignTokens.mutedInk)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if project.pendingCount > 0 {
                Text("\(project.pendingCount) 个作业等待服务器确认").foregroundStyle(DesignTokens.warning)
            }
        }
        .font(Typography.body)
    }

    private func load() async {
        let generation = retry
        let rows = await store.projectDelegations()
        guard !Task.isCancelled, !submitting, error == nil, generation == retry else { return }
        guard let rows else {
            error = "无法读取最新委托，请重新读取。"
            return
        }
        let updated = rows.filter(\.needsReview)
        if updated != projects { result = nil }
        projects = updated
    }

    private func revoke(_ project: ProjectDelegation) {
        guard !submitting else { return }
        submitting = true
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = "撤销「\(project.id)」的委托？"
        let scope = project.groups.joined(separator: "、")
        alert.informativeText = """
        \(scope) · 并发上限 \(project.maxGPUs ?? 0) 张卡
        撤销后停止派发新任务。正在运行的任务会继续，已送达的作业需等待服务器确认。
        """
        alert.addButton(withTitle: "返回").keyEquivalent = "\r"
        alert.addButton(withTitle: "撤销委托").hasDestructiveAction = true
        guard alert.runModal() == .alertSecondButtonReturn else {
            submitting = false
            return
        }
        result = nil
        store.revokeProject(project) { saved, message in
            submitting = false
            guard let saved else {
                error = message
                return
            }
            retry += 1
            projects = projects?.map { $0.id == saved.id ? saved : $0 }.filter(\.needsReview)
            result = "已撤销委托"
        }
    }
}
