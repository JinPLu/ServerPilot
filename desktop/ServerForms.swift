import AppKit
import SwiftUI

/// Show the same trust challenge that the agent receives during registration.
struct ServerVerification: View {
    @ObservedObject var store: BrokerStore
    let endpoint: EndpointRecord
    @State private var key: BrokerStore.HostKey?
    @State private var message: String?
    @State private var failure: String?
    @State private var checking = false
    @State private var connected = false

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            if connected {
                Text(message ?? "已连接").foregroundStyle(DesignTokens.success)
            } else {
                if let key {
                    VStack(alignment: .leading, spacing: 6) {
                        Label(key.replacing ? "主机指纹已变更，请核对后再替换" : "请核对主机指纹",
                              systemImage: "checkmark.shield")
                            .font(Typography.label)
                            .foregroundStyle(key.replacing ? DesignTokens.danger : DesignTokens.warning)
                        Text(key.address + " · " + key.algorithm)
                            .font(Typography.identity)
                        Text(key.fingerprint)
                            .font(Typography.command)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    .textSelection(.enabled)
                } else if failure == nil {
                    Text(message ?? endpoint.monitorDetail ?? endpoint.monitorLabel)
                        .font(Typography.identity)
                        .fixedSize(horizontal: false, vertical: true)
                }
                if let failure { InlineValidation(message: failure) }
                HStack {
                    if let key {
                        Button("核对并信任…") {
                            if confirmHostKey(key) { verify(trusting: key) }
                        }
                        .buttonStyle(SecondaryActionButtonStyle())
                    }
                    Button("重新检查连接") { verify() }
                        .buttonStyle(SecondaryActionButtonStyle())
                    if checking { ProgressView().controlSize(.small) }
                }
                .disabled(checking || !store.allowsMutations || store.mutatingEndpointIDs.contains(endpoint.id))
            }
        }
        .task {
            guard store.canRefresh, endpoint.monitorErrorCode == "host_key_rejected" else { return }
            checking = true
            let pending = await store.pendingHostKey(for: endpoint)
            guard !Task.isCancelled else { return }
            checking = false
            key = pending
            if pending == nil { message = "请重新检查连接以获取当前主机指纹。" }
        }
    }

    private func verify(trusting trusted: BrokerStore.HostKey? = nil) {
        guard !checking else { return }
        failure = nil
        checking = true
        store.verifyEndpoint(id: endpoint.id, trusting: trusted) { result, error in
            checking = false
            key = result?.hostKey
            connected = result?.reachable == true
            message = result?.message
            failure = error
        }
    }

    private func confirmHostKey(_ key: BrokerStore.HostKey) -> Bool {
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = key.replacing ? "替换这台服务器的主机密钥？" : "信任这台服务器的主机密钥？"
        let action = key.replacing ? "将替换本机保存的主机密钥。" : "将保存这台服务器的主机密钥。"
        alert.informativeText = "\(key.address) · \(key.algorithm)\n\(key.fingerprint)\n\n\(action)仅在指纹核对一致后确认。"
        alert.addButton(withTitle: "返回").keyEquivalent = "\r"
        alert.addButton(withTitle: "信任并复查").hasDestructiveAction = key.replacing
        return alert.runModal() == .alertSecondButtonReturn
    }
}
