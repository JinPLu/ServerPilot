import AppKit
import SwiftUI

struct SettingsDashboard: View {
    @ObservedObject var store: BrokerStore

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                if store.supportsCollectorSettings {
                    section("数据采集") { intervalControl }
                }
                if store.supportsMcpEntry {
                    section("Agent MCP") { mcpEntry }
                }
                section("本机服务") {
                    fact("连接", connectionValue)
                    Divider()
                    fact("服务地址", store.serviceAddress)
                    Divider()
                    fact("版本", store.serviceInfo?.version ?? "—")
                }
                section("数据状态") {
                    fact("快照", snapshotValue)
                    Divider()
                    fact("清单", inventoryValue)
                    Divider()
                    fact("资源变更", mutationValue)
                }
            }
            .padding(.horizontal, 24)
            .padding(.vertical, 20)
            .frame(maxWidth: 720, alignment: .leading)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .background(DesignTokens.page)
        .task(id: store.serviceInfo) {
            guard store.canRefresh else { return }
            store.requestCollectorSettings()
            store.requestMcpEntry()
        }
    }

    private func section<Content: View>(_ title: String, @ViewBuilder content: @escaping () -> Content) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(title)
                .font(Typography.sectionTitle)
                .foregroundStyle(DesignTokens.ink)
                .accessibilityAddTraits(.isHeader)
            HomeCard(padding: 14) {
                VStack(alignment: .leading, spacing: 10, content: content)
                    .font(Typography.body)
                    .foregroundStyle(DesignTokens.ink)
            }
        }
    }

    private func fact(_ label: String, _ value: String) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 16) {
            Text(label).fixedSize()
            Spacer(minLength: 0)
            Text(value)
                .monospacedDigit()
                .foregroundStyle(DesignTokens.mutedInk)
                .multilineTextAlignment(.trailing)
                .textSelection(.enabled)
                .fixedSize(horizontal: false, vertical: true)
        }
        .accessibilityElement(children: .combine)
    }

    private var intervalControl: some View {
        HStack {
            Text("服务器采集间隔")
            Spacer()
            if let settings = store.collectorSettings {
                // Keep showing the confirmed value while the change is in flight.
                Picker(
                    "数据采集间隔",
                    selection: Binding(
                        get: { settings.intervalSeconds },
                        set: { store.updateCollectorInterval($0) { _, _ in } }
                    )
                ) {
                    ForEach(settings.allowedIntervals, id: \.self) { seconds in
                        Text("\(seconds) 秒").tag(seconds)
                    }
                }
                .pickerStyle(.segmented)
                .labelsHidden()
                .frame(width: 210)
                .accessibilityLabel("数据采集间隔")
                .accessibilityValue("\(settings.intervalSeconds) 秒")
                .disabled(store.collectorSettingsLoading || !store.canUpdateCollectorSettings)
                .help("在各台服务器上运行只读探针的间隔")
            } else if store.collectorSettingsLoading {
                Text("正在读取…").foregroundStyle(DesignTokens.mutedInk)
            } else {
                retry("无法读取采集间隔", action: store.requestCollectorSettings)
            }
        }
    }

    @ViewBuilder
    private var mcpEntry: some View {
        if let command = store.mcpEntry?.command, let config = store.mcpEntry?.configJSON {
            HStack(spacing: 12) {
                Text("入口路径").fixedSize()
                Spacer(minLength: 0)
                Text(command)
                    .font(Typography.command)
                    .foregroundStyle(DesignTokens.mutedInk)
                    .textSelection(.enabled)
                    .lineLimit(1)
                    .truncationMode(.middle)
                    .help(command)
                CopyTextButton(text: command, label: "复制入口路径")
            }
            Divider()
            HStack(alignment: .firstTextBaseline, spacing: 12) {
                DisclosureGroup("mcpServers 配置") {
                    Text(config)
                        .font(Typography.command)
                        .textSelection(.enabled)
                        .fixedSize(horizontal: false, vertical: true)
                        .padding(.top, 8)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                Spacer(minLength: 0)
                CopyTextButton(text: config, label: "复制 mcpServers 配置")
            }
        } else if store.mcpEntryLoading {
            Text("正在读取 MCP 入口…").foregroundStyle(DesignTokens.mutedInk)
        } else if store.mcpEntry?.available == false {
            retry("未找到 serverpilot-mcp，请在项目目录安装后重试。", action: store.requestMcpEntry)
            Text("uv tool install --force .")
                .font(Typography.command)
                .textSelection(.enabled)
        } else {
            retry("无法读取 MCP 入口", action: store.requestMcpEntry)
        }
    }

    private func retry(_ message: String, action: @escaping () -> Void) -> some View {
        HStack(spacing: 12) {
            Text(message).foregroundStyle(DesignTokens.danger)
            Spacer(minLength: 0)
            Button("重试", action: action)
                .buttonStyle(SecondaryActionButtonStyle())
                .disabled(!store.canRefresh)
                .accessibilityHint(message)
        }
    }

    private var connectionValue: String {
        // A fixture is connected to an in-memory snapshot, never to a live service.
        guard store.canRefresh else { return store.isConnected ? "只读测试数据" : "正在连接" }
        if store.freshness == .waiting { return "正在连接" }
        return store.isConnected ? "已连接" : "未连接"
    }

    private var snapshotValue: String {
        let state = switch store.freshness {
        case .fresh: "最新"
        case .stale: "上次数据"
        case .failed: "获取失败"
        case .waiting: "等待中"
        }
        guard let revision = store.snapshot.snapshotRevision else { return state }
        return "\(state) · 修订 \(revision)"
    }

    private var inventoryValue: String {
        guard let snapshot = store.lastGoodSnapshot else { return "—" }
        return "\(snapshot.endpoints.count) 台服务器 · \(snapshot.gpus.count) 张 GPU · \(snapshot.leases.count) 个租约"
    }

    private var mutationValue: String {
        guard store.canRefresh else { return store.isConnected ? "测试数据只读" : "正在连接" }
        return store.allowsMutations ? "可执行" : store.mutationUnavailableReason
    }
}
