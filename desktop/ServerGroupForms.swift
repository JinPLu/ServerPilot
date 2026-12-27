import SwiftUI

struct ManageServerGroupsSheet: View {
    @ObservedObject var store: BrokerStore
    @Environment(\.dismiss) private var dismiss
    @State private var listHeight: CGFloat?
    @State private var deleting = false
    @State private var error: String?

    private var groups: [ServerGroupRecord] {
        store.snapshot.serverGroups.sorted {
            $0.displayName.localizedStandardCompare($1.displayName) == .orderedAscending
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            SheetTitle(icon: "rectangle.3.group", title: "服务器组", subtitle: "")
            if groups.isEmpty {
                Text("还没有服务器组。")
                    .foregroundStyle(DesignTokens.mutedInk)
            } else {
                ScrollView {
                    VStack(spacing: 8) {
                        ForEach(groups) { group in
                            groupRow(group)
                        }
                    }
                    .onGeometryChange(for: CGFloat.self) { $0.size.height } action: { height in
                        listHeight = height.rounded(.up)
                    }
                }
                .frame(height: min(348, listHeight ?? CGFloat(groups.count) * 64))
            }
            if let error {
                InlineValidation(message: error)
                    .fixedSize(horizontal: false, vertical: true)
            }
            HStack {
                Spacer()
                Button("完成") { dismiss() }
                    .keyboardShortcut(.cancelAction)
            }
        }
        .padding(24)
        .frame(width: 520)
        .disabled(deleting)
        .interactiveDismissDisabled(deleting)
        .background(VisualEffect(material: .hudWindow, blendingMode: .behindWindow))
    }

    private func groupRow(_ group: ServerGroupRecord) -> some View {
        let members = store.snapshot.endpoints(inGroup: group.id)
        return VStack(alignment: .leading, spacing: 0) {
            if members.isEmpty {
                HStack(spacing: 12) {
                    groupLabel(group, count: 0)
                        .padding(.leading, 16)
                    Button("删除…") { delete(group) }
                        .buttonStyle(.borderless)
                        .foregroundStyle(DesignTokens.danger)
                        .disabled(!store.allowsMutations || !store.supportsServerGroupCRUD || group.version == nil)
                        .accessibilityLabel("删除服务器组 \(group.displayName)")
                }
            } else {
                DisclosureGroup {
                    VStack(alignment: .leading, spacing: 8) {
                        Divider()
                        ForEach(members.sorted(by: {
                            $0.connectionAddress.localizedStandardCompare($1.connectionAddress) == .orderedAscending
                        })) { member in
                            Text(member.connectionAddress)
                                .font(Typography.rowPrimary)
                                .foregroundStyle(DesignTokens.ink)
                                .textSelection(.enabled)
                        }
                    }
                    .padding(.top, 10)
                } label: {
                    groupLabel(group, count: members.count)
                }
                .accessibilityIdentifier("group-members-\(group.id)")
            }
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            DesignTokens.ink.opacity(DesignTokens.Alpha.hairline),
            in: RoundedRectangle(cornerRadius: DesignTokens.Radius.panel, style: .continuous)
        )
    }

    private func groupLabel(_ group: ServerGroupRecord, count: Int) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text(group.displayName)
                    .font(Typography.label)
                    .foregroundStyle(DesignTokens.ink)
                Text("\(count) 台")
                    .font(Typography.rowValue)
                    .foregroundStyle(DesignTokens.mutedInk)
                    .fixedSize()
            }
            if !group.description.isEmpty {
                Text(group.description)
                    .font(Typography.annotation)
                    .foregroundStyle(DesignTokens.mutedInk)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func delete(_ group: ServerGroupRecord) {
        guard !deleting, confirmServerGroupDelete(group) else { return }
        guard store.snapshot.serverGroup(id: group.id)?.version == group.version,
              store.snapshot.endpoints(inGroup: group.id).isEmpty else {
            error = "服务器组已变更，请核对后再删除。"
            return
        }
        error = nil
        deleting = true
        store.deleteServerGroup(group) { success, message in
            deleting = false
            if !success { error = message }
        }
    }
}
