import AppKit
import SwiftUI

private func cardSummary(_ location: AllocationLocationRecord) -> String {
    let cards = location.devices.compactMap(\.physicalIndex).sorted()
    let count = location.gpuCount
    guard !cards.isEmpty else {
        return count > 0 ? "\(count) 张 GPU，卡号待确认" : "0 张 GPU"
    }
    let indices = cards.map(String.init).joined(separator: "、")
    return cards.count == count ? "GPU \(indices)" : "GPU \(indices)，另有 \(count - cards.count) 张待确认"
}

private func cardUsage(percent: Int?, used: Int?, total: Int?) -> String {
    let load = percent.map { "\($0)%" } ?? "未知"
    let memory: String
    if let used, let total, total > 0 {
        memory = String(format: "%.1f / %.1f GiB", Double(used) / 1024, Double(total) / 1024)
    } else {
        memory = used.map(memoryMiBLabel) ?? "未知"
    }
    return "利用率 \(load) · 显存 \(memory)"
}

struct AllocationFactsView: View {
    let allocation: ResourceAllocationRecord

    private var locations: String {
        guard !allocation.locations.isEmpty else { return "分配位置待确认" }
        return allocation.locations.map { "\($0.node) · \(cardSummary($0))" }.joined(separator: "\n")
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            if let task = allocation.taskReference {
                Text(task).font(Typography.rowPrimary)
            }
            HStack(alignment: .firstTextBaseline, spacing: 12) {
                Text(locations).font(Typography.identity).textSelection(.enabled)
                Spacer(minLength: 0)
                Text(allocation.stateLabel)
                    .foregroundStyle(allocation.fresh ? DesignTokens.mutedInk : DesignTokens.warning)
                Text(allocation.expiresAt.map { "到期 \(formattedTimestamp($0))" } ?? "到期时间未知")
                    .foregroundStyle(DesignTokens.mutedInk)
            }
            .font(Typography.annotation)
            .monospacedDigit()

            if allocation.lastError != nil {
                Text(allocation.state == "release_pending"
                     ? "集群尚未确认归还，任务可能仍在运行。"
                     : "集群未确认分配结果，请刷新后核对。")
                    .font(Typography.annotation)
                    .foregroundStyle(DesignTokens.warning)
            }
            if !allocation.fresh, let confirmed = allocation.confirmedAt {
                Text("上次确认于 \(formattedTimestamp(confirmed))，位置和占用可能已变化。")
                    .font(Typography.annotation)
                    .foregroundStyle(DesignTokens.warning)
            }
            if allocation.fresh && allocation.workloadFresh && allocation.locations.contains(where: { !$0.devices.isEmpty }) {
                DisclosureGroup {
                    ForEach(allocation.locations) { location in
                        ForEach(location.devices) { device in
                            let usage = cardUsage(
                                percent: device.gpuUtilizationPercent.map { Int($0.rounded()) },
                                used: device.memoryUsedMiB, total: device.totalVRAMMiB
                            )
                            let count = device.runningProcessCount.map(String.init) ?? "未知"
                            HStack(spacing: 12) {
                                Text("\(location.node) · GPU \(device.physicalIndex.map(String.init) ?? "卡号待确认")")
                                Spacer(minLength: 0)
                                Text("\(usage) · 计算进程 \(count)")
                            }
                            .monospacedDigit()
                        }
                    }
                } label: {
                    Text("逐卡用量 · \(formattedTimestamp(allocation.workloadObservedAt))")
                }
                .font(Typography.annotation)
                .accessibilityIdentifier("allocation-gpu-usage")
            } else if !allocation.locations.isEmpty {
                Text("当前用量未知")
                    .font(Typography.annotation)
                    .foregroundStyle(DesignTokens.mutedInk)
            }
            if let accounting = allocation.accounting { JobAccountingView(accounting: accounting) }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

struct NodeAllocationSheet: View {
    @ObservedObject var store: BrokerStore
    let endpoint: EndpointRecord
    let node: SchedulerNodeRecord
    let openServer: () -> Void
    @Environment(\.dismiss) private var dismiss
    @State private var releaseErrors: [String: String] = [:]

    private func allocations(for lease: LeaseRecord) -> [ResourceAllocationRecord] {
        lease.allocations.filter {
            $0.endpointID == endpoint.id && $0.locations.contains { $0.node == node.name }
        }
    }

    var body: some View {
        let server = store.snapshot.endpoint(id: endpoint.id)
        let currentNode = server?.nodes.first { $0.name == node.name }
        let leases = (store.snapshot.leasesByEndpoint[endpoint.id] ?? []).filter { !allocations(for: $0).isEmpty }
        let external = (server?.externalAllocations ?? []).filter { $0.locations.contains { $0.node == node.name } }
        let fresh = store.freshness == .fresh && server?.monitorStatus == "ONLINE" && currentNode != nil
        VStack(alignment: .leading, spacing: 16) {
            HStack {
                SheetTitle(icon: "server.rack", title: node.name, subtitle: nodeStatus(fresh ? currentNode : nil))
                Spacer()
                Button("查看服务器详情") {
                    dismiss()
                    openServer()
                }
                .buttonStyle(.link)
                .disabled(server == nil)
            }
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    ForEach(leases) { lease in
                        taskRow(lease)
                        Divider()
                    }
                    ForEach(external) { job in
                        externalRow(job)
                        Divider()
                    }
                    if leases.isEmpty && external.isEmpty {
                        Text(fresh ? "未查到关联任务或外部作业。" : "当前任务待确认。")
                            .font(Typography.identity)
                            .foregroundStyle(DesignTokens.mutedInk)
                    }
                    nodeUsage(server?.resourceNodes.first { $0.id == node.name }, fresh: fresh)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            HStack { Spacer(); Button("完成") { dismiss() }.keyboardShortcut(.defaultAction) }
        }
        .padding(24).frame(width: 700, height: 480)
    }

    private func nodeStatus(_ current: SchedulerNodeRecord?) -> String {
        guard let current else { return "节点状态待确认" }
        return "\(schedulerNodeStateLabel(current.state)) · 已分配 \(current.allocatedGPUs) / \(current.totalGPUs) 张 GPU"
    }

    private func taskRow(_ lease: LeaseRecord) -> some View {
        let returning = lease.returnPending || store.releasingLeaseIDs.contains(lease.id)
        return VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text("\(lease.projectID) · \(lease.taskReference ?? lease.purpose ?? "未命名任务")")
                    .font(Typography.label)
                Spacer()
                Button(returning ? "归还中" : "归还分配") {
                    let processes = store.snapshot.processesToStop(holding: lease)
                    guard confirmLeaseRelease(lease, processes: processes) else { return }
                    releaseErrors[lease.id] = nil
                    store.releaseLease(lease, confirmedProcesses: processes.ending + processes.leaving) { _, error in
                        releaseErrors[lease.id] = error
                    }
                }
                .fixedSize()
                .disabled(!store.allowsMutations || returning)
                .help("归还整个分配，集群可能终止其中仍在运行的程序。")
            }
            if let error = releaseErrors[lease.id] { InlineValidation(message: error) }
            ForEach(allocations(for: lease)) { allocation in
                AllocationFactsView(allocation: allocation)
            }
        }
    }

    private func externalRow(_ job: ExternalAllocationRecord) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("\(job.name ?? "外部作业") · \(job.owner ?? "本人账号")")
                .font(Typography.label)
            if let location = job.locations.first(where: { $0.node == node.name }) {
                Text("\(cardSummary(location)) · \(externalState(job.state)) · \(formattedTimestamp(job.observedAt))")
                    .font(Typography.identity)
                    .monospacedDigit()
            }
            if let accounting = job.accounting { JobAccountingView(accounting: accounting) }
            Text("外部管理，无法在此归还。")
                .font(Typography.annotation)
                .foregroundStyle(DesignTokens.mutedInk)
        }
    }

    private func externalState(_ state: String) -> String {
        switch state {
        case "active": return "已分配"
        case "released": return "已归还"
        case "expired": return "已到期"
        case "failed": return "失败"
        default: return "状态待确认"
        }
    }

    @ViewBuilder
    private func nodeUsage(_ sample: ResourceNodeRecord?, fresh: Bool) -> some View {
        if let sample, fresh && sample.fresh {
            let cards = store.snapshot.gpus(for: endpoint).filter { sample.gpuIDs.contains($0.id) }
            if !cards.isEmpty {
                DisclosureGroup {
                    ForEach(cards) { gpu in
                        VStack(alignment: .leading, spacing: 4) {
                            HStack {
                                Text("GPU \(gpu.index) · \(shortGPUModel(gpu.name))")
                                Spacer()
                                Text(cardUsage(percent: gpu.utilization, used: gpu.memoryUsedMiB, total: gpu.totalVRAMMiB))
                            }
                            .font(Typography.identity)
                            .monospacedDigit()
                            GPUProcessesView(gpu: gpu)
                        }
                        .padding(.vertical, 6)
                    }
                } label: {
                    Text("节点用量与进程 · \(formattedTimestamp(sample.observedAt))")
                        .font(Typography.identity)
                }
                .accessibilityIdentifier("node-gpu-usage")
            } else {
                Text("节点逐卡用量未知。").font(Typography.annotation).foregroundStyle(DesignTokens.mutedInk)
            }
        } else {
            Text(sample?.message == nil ? "节点用量尚未更新。" : "节点采集失败，当前用量未知。")
                .font(Typography.annotation)
                .foregroundStyle(DesignTokens.warning)
        }
    }
}

struct JobAccountingView: View {
    let accounting: JobAccountingRecord
    var body: some View {
        let cpu = accounting.cpuSeconds.map { String(format: "%.0f 核秒", $0) } ?? "未知"
        let memory = accounting.rssMiB.map { String(format: "%.1f GiB", $0 / 1024) } ?? "未知"
        Text("作业累计 CPU \(cpu) · 常驻内存 \(memory) · \(formattedTimestamp(accounting.observedAt))")
            .font(Typography.annotation)
            .monospacedDigit()
            .foregroundStyle(DesignTokens.mutedInk)
    }
}

struct GPUProcessesView: View {
    let gpu: GPURecord

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            ForEach(gpu.processes) { process in
                let name = (process.executable as NSString).lastPathComponent
                let memory = process.memoryMiB.map(memoryMiBLabel) ?? "显存未知"
                Text("\(process.username ?? "用户未知") · \(name) · PID \(String(process.pid)) · \(memory)")
                    .font(Typography.annotation)
                    .monospacedDigit()
                    .textSelection(.enabled)
            }
            if gpu.processes.isEmpty {
                Text("上次采集未记录到计算进程。")
                    .font(Typography.annotation)
                    .foregroundStyle(DesignTokens.mutedInk)
            }
        }
    }
}
