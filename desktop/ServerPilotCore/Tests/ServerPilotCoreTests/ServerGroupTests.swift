import Foundation
import Testing
@testable import ServerPilotCore

@MainActor
@Suite(.serialized) struct ServerGroupTests {
    @Test func movingNeedsOnlyADestinationAndKeepsConnectionDetails() throws {
        let endpoint = try #require(EndpointRecord(raw: [
            "id": "node-a2", "host": "gpu.test", "ssh_user": "collector",
            "version": "endpoint-1", "server_group_id": "lab-b",
            "workspace_path": "/work/override", "workspace_path_override": "/work/override",
        ]))
        let snapshot = BrokerSnapshot(envelope: Self.groupedEnvelope())
        let target = try #require(snapshot.serverGroup(id: "lab-a"))
        let join = try ServerMove(endpoint, to: target)
        #expect(join.endpoint.version == "endpoint-1" && join.groupVersion == "version-1")
        #expect(join.draft.serverGroupID == target.id && join.draft.workspacePath.isEmpty)
        #expect(join.draft.sshUser == "collector" && join.draft.observationProfile == endpoint.observationProfile)
        #expect(join.draft.workspacePathOverride == nil)
        let leave = try ServerMove(endpoint, to: nil)
        #expect(leave.draft.includesGroupAssignment && leave.draft.serverGroupID == nil)
        #expect(leave.draft.workspacePath == "/work/override" && leave.draft.workspacePathOverride == nil)
        let unversioned = try #require(snapshot.serverGroup(id: "lab-b"))
        #expect(throws: EndpointDraftError.self) { try ServerMove(endpoint, to: unversioned) }
    }

    @Test func aGroupNameIsTheOnlyUserFacingIdentity() throws {
        for name in ["训练组", "Training Lab", "3090 机器", "A", "Ünïcödé — 组 2"] {
            let draft = try ServerGroupDraft(displayName: name, workspacePath: "/data")
            #expect(draft.displayName == name)
        }
        let snapshot = BrokerSnapshot(envelope: Self.groupedEnvelope())
        #expect(snapshot.serverGroup(id: "lab-a")?.version == "version-1")
    }

    @Test func schedulerNodesPreserveDrainedNodesAndSortNaturally() throws {
        let capacity = try #require(EndpointRecord(raw: [
            "id": "cluster", "host": "login", "ssh_user": "user",
            "nodes": [
                ["name": "gnode10", "state": "drain", "total_gpus": 8,
                 "allocated_gpus": 0, "schedulable": false],
                ["name": "gnode2", "state": "mix", "total_gpus": 8,
                 "allocated_gpus": 5, "schedulable": true],
            ],
        ]))
        #expect(capacity.nodes.map(\.name) == ["gnode2", "gnode10"])
        #expect(capacity.nodes[0].freeGPUs == 3)
        #expect(capacity.nodes[1].freeGPUs == 8)
        #expect(!capacity.nodes[1].schedulable)
    }

    @Test func providerAllocationPreservesPhysicalAndEnvironmentDeviceIdentities() throws {
        let lease = try #require(LeaseRecord(raw: [
            "id": "lease-provider", "actor_id": "tester", "project_id": "project-a", "task_ref": "training", "gpu_ids": [],
            "allocations": [[
                "id": "application", "endpoint_id": "cluster", "allocation_ref": "901",
                "state": "active", "release_granularity": "allocation", "fresh": false,
                "expires_at": "2026-09-08T09:00:00Z",
                "locations": [["node": "node07", "gpu_count": 2, "devices": [
                    ["gpu_uuid": "GPU-a", "physical_index": 4, "device_selector": "0"],
                    ["gpu_uuid": "GPU-b"],
                ]]],
                "entry": ["kind": "allocation", "host": "login.example", "port": 22, "user": "alice",
                          "workspace_path": "/work", "argv": ["provider-enter", "901"], "verified": false],
            ]],
        ]))
        let allocation = try #require(lease.allocations.first)
        #expect(lease.gpuCount == 2)
        #expect(allocation.locations[0].node == "node07")
        #expect(allocation.locations[0].devices[0].physicalIndex == 4)
        #expect(allocation.locations[0].devices[0].deviceSelector == "0")
        #expect(allocation.locations[0].devices[1].physicalIndex == nil)
        #expect(allocation.locations[0].devices[1].deviceSelector == nil)
        #expect(allocation.entry?.verified == false)
        #expect(allocation.expiresAt == "2026-09-08T09:00:00Z")
        #expect(allocation.stateLabel == "位置待重新确认")
    }

    @Test func testSnapshotDecodesServerGroupsAndEndpointAssignment() throws {
        let snapshot = BrokerSnapshot(envelope: Self.groupedEnvelope())
        #expect(snapshot.serverGroups.map(\.id) == ["lab-a", "lab-b"])
        #expect(snapshot.serverGroup(id: "lab-a")?.displayName == "Lab A")
        #expect(snapshot.serverGroup(id: "lab-a")?.workspacePath == "/srv/lab-a")
        #expect(snapshot.serverGroup(id: "lab-a")?.description == "shared A100 pool")

        let inherited = try #require(snapshot.endpoint(id: "node-a1"))
        #expect(inherited.serverGroupID == "lab-a")
        #expect(inherited.workspacePath == "/srv/lab-a")
        #expect(inherited.workspacePathOverride == nil)
        #expect(inherited.inheritsGroupWorkspacePath)
        #expect(snapshot.serverGroup(for: inherited)?.id == "lab-a")

        let overridden = try #require(snapshot.endpoint(id: "node-a2"))
        #expect(overridden.serverGroupID == "lab-a")
        #expect(overridden.workspacePath == "/mnt/override-a2")
        #expect(overridden.workspacePathOverride == "/mnt/override-a2")
        #expect(!(overridden.inheritsGroupWorkspacePath))

        let ungrouped = try #require(snapshot.endpoint(id: "solo-1"))
        #expect(ungrouped.serverGroupID == nil)
        #expect(ungrouped.workspacePath == "/srv/solo")
        #expect(ungrouped.workspacePathOverride == nil)
        #expect(!(ungrouped.inheritsGroupWorkspacePath))
    }

    @Test func testGroupingHelpersSeparateMembershipFromUngroupedEndpoints() throws {
        let snapshot = BrokerSnapshot(envelope: Self.groupedEnvelope())
        #expect(snapshot.endpoints(inGroup: "lab-a").map(\.id) == ["node-a1", "node-a2"])
        #expect(snapshot.endpoints(inGroup: "lab-b").map(\.id) == ["node-b1"])
        #expect(snapshot.ungroupedEndpoints.map(\.id) == ["solo-1"])
        #expect(snapshot.endpoints(inGroup: "missing").isEmpty)
    }

    @Test func testMissingServerGroupsKeepsLegacyEndpointsCompatible() throws {
        let snapshot = try Self.fixtureSnapshot(named: "1")
        #expect(snapshot.serverGroups.isEmpty)
        #expect(snapshot.ungroupedEndpoints.map(\.id) == snapshot.endpoints.map(\.id))
        let endpoint = try #require(snapshot.endpoints.first)
        #expect(endpoint.serverGroupID == nil)
        #expect(endpoint.workspacePathOverride == nil)
        #expect(endpoint.workspacePath == "/srv/serverpilot-fixtures")
        #expect(!(endpoint.inheritsGroupWorkspacePath))
        #expect(snapshot.serverGroup(for: endpoint) == nil)
    }

    @Test func testStorageGroupLabelIsNotPromotedToServerGroup() throws {
        let endpoint = try #require(EndpointRecord(raw: [
            "id": "gpu-node-01",
            "host": "10.0.0.1",
            "ssh_user": "gpu",
            "workspace_path": "/srv/legacy",
            "storage_group": "fixture",
            "monitor": ["status": "ONLINE"],
        ]))
        #expect(endpoint.serverGroupID == nil)
        #expect(endpoint.workspacePathOverride == nil)
        #expect(endpoint.workspacePath == "/srv/legacy")
        #expect(!(endpoint.inheritsGroupWorkspacePath))
    }

    @Test func testServerGroupRecordRejectsEnvironmentMapAndExecutionFields() {
        #expect(ServerGroupRecord(raw: [
            "id": "lab-a",
            "display_name": "Lab A",
            "workspace_path": "/srv/lab-a",
            "environment_notes": ["CUDA_HOME": "/usr/local/cuda"],
        ]) == nil)
        #expect(ServerGroupRecord(raw: [
            "id": "lab-a",
            "display_name": "Lab A",
            "workspace_path": "/srv/lab-a",
            "environment": ["PATH": "/bin"],
        ]) == nil)
        #expect(ServerGroupRecord(raw: [
            "id": "lab-a",
            "display_name": "Lab A",
            "workspace_path": "/srv/lab-a",
            "command": "nvidia-smi",
        ]) == nil)
        #expect(ServerGroupRecord(raw: [
            "id": "lab-a",
            "workspace_path": "relative/path",
        ]) == nil)
        #expect(ServerGroupRecord(raw: [
            "id": "lab-a",
            "display_name": "Lab A",
            "workspace_path": "/srv/lab-a",
            "environment_notes": "CUDA_HOME is under /usr/local/cuda",
            "description": "plain notes only",
        ]) != nil)
    }

    @Test func testServerGroupDraftRequiresNameAbsolutePathAndPlainDescription() throws {
        let draft = try ServerGroupDraft(
            displayName: " Lab A ", workspacePath: "/srv/lab-a", description: " shared pool "
        )
        #expect(draft.displayName == "Lab A")
        #expect(draft.workspacePath == "/srv/lab-a")
        #expect(draft.description == "shared pool")
        #expect(throws: Never.self) { try ServerGroupDraft(
            displayName: String(repeating: "n", count: 120),
            workspacePath: "/srv/lab-a", description: String(repeating: "d", count: 1_000)
        ) }
        for name in ["", " ", "Lab\nA", String(repeating: "n", count: 121)] {
            #expect(throws: (any Error).self) { try ServerGroupDraft(
                displayName: name, workspacePath: "/srv/lab-a"
            ) }
        }
        for invalid in ["bad\0notes", String(repeating: "d", count: 1_001)] {
            #expect(throws: (any Error).self) { try ServerGroupDraft(
                displayName: "Lab A", workspacePath: "/srv/lab-a", description: invalid
            ) }
        }
        for invalid in ["", "relative/path"] {
            #expect(throws: (any Error).self) { try ServerGroupDraft(
                displayName: "Lab A", workspacePath: invalid
            ) }
        }
    }

    @Test func testEndpointDraftAllowsInheritedPathWhenGroupedAndRejectsOverrideWithoutGroup() throws {
        let inherited = try EndpointDraft(
            host: "gpu.example.test",
            port: 22,
            sshUser: "collector",
            workspacePath: "",
            observationProfile: "linux-nvidia",
            suppliedID: "node-a1",
            serverGroupID: "lab-a"
        )
        #expect(inherited.serverGroupID == "lab-a")
        #expect(inherited.workspacePath == "")
        #expect(inherited.workspacePathOverride == nil)

        let overridden = try EndpointDraft(
            host: "gpu.example.test",
            port: 22,
            sshUser: "collector",
            workspacePath: "/mnt/override",
            observationProfile: "linux-nvidia",
            suppliedID: "node-a2",
            serverGroupID: "lab-a",
            workspacePathOverride: "/mnt/override"
        )
        #expect(overridden.workspacePathOverride == "/mnt/override")

        #expect(throws: (any Error).self) { try EndpointDraft(
            host: "gpu.example.test",
            port: 22,
            sshUser: "collector",
            workspacePath: "",
            observationProfile: "linux-nvidia",
            suppliedID: "solo-1"
        ) }
        #expect(throws: (any Error).self) { try EndpointDraft(
            host: "gpu.example.test",
            port: 22,
            sshUser: "collector",
            workspacePath: "/srv/solo",
            observationProfile: "linux-nvidia",
            suppliedID: "solo-1",
            workspacePathOverride: "/mnt/override"
        ) }
    }

    @Test func testLegacyEndpointUpdatePayloadOmitsGroupFields() throws {
        let draft = try EndpointUpdateDraft(
            sshUser: "collector",
            workspacePath: "/srv/storyboard",
            observationProfile: "server-script-v1"
        )
        let payload = BrokerStore.endpointUpdatePayload(draft, version: "host-v1", groupVersion: nil)
        #expect(Set(payload.keys) == ["expected_version", "ssh_user", "workspace_path", "observation_profile"])
        #expect(payload["ssh_user"] as? String == "collector")
        #expect(payload["workspace_path"] as? String == "/srv/storyboard")
        #expect(payload["observation_profile"] as? String == "server-script-v1")
    }

    @Test func testGroupedEndpointPayloadsSendNullableOverrideAndOmitEffectivePath() throws {
        let inheritedCreate = try EndpointDraft(
            host: "gpu.example.test",
            port: 22,
            sshUser: "collector",
            workspacePath: "/srv/lab-a",
            observationProfile: "linux-nvidia",
            suppliedID: "node-a1",
            serverGroupID: "lab-a"
        )
        let inheritedCreatePayload = BrokerStore.endpointCreatePayload(inheritedCreate)
        #expect(inheritedCreatePayload["server_group_id"] as? String == "lab-a")
        #expect(inheritedCreatePayload["workspace_path_override"] is NSNull)
        #expect(inheritedCreatePayload["workspace_path"] == nil)
        #expect(!(Set(inheritedCreatePayload.keys).contains("workspace_path")))

        let overrideCreate = try EndpointDraft(
            host: "gpu.example.test",
            port: 22,
            sshUser: "collector",
            workspacePath: "/mnt/override",
            observationProfile: "linux-nvidia",
            suppliedID: "node-a2",
            serverGroupID: "lab-a",
            workspacePathOverride: "/mnt/override"
        )
        let overrideCreatePayload = BrokerStore.endpointCreatePayload(overrideCreate)
        #expect(overrideCreatePayload["server_group_id"] as? String == "lab-a")
        #expect(overrideCreatePayload["workspace_path_override"] as? String == "/mnt/override")
        #expect(overrideCreatePayload["workspace_path"] == nil)

        let assigned = try EndpointUpdateDraft(
            sshUser: "collector",
            workspacePath: "/srv/lab-a",
            observationProfile: "linux-nvidia",
            serverGroupID: "lab-a",
            workspacePathOverride: nil
        )
        let assignedPayload = BrokerStore.endpointUpdatePayload(assigned, version: "host-v1", groupVersion: nil)
        #expect(Set(assignedPayload.keys) == ["expected_version", "ssh_user", "observation_profile", "server_group_id", "workspace_path_override"])
        #expect(assignedPayload["server_group_id"] as? String == "lab-a")
        #expect(assignedPayload["workspace_path_override"] is NSNull)
        #expect(assignedPayload["workspace_path"] == nil)

        let unassigned = try EndpointUpdateDraft(
            sshUser: "collector",
            workspacePath: "/srv/solo",
            observationProfile: "linux-nvidia",
            serverGroupID: nil,
            workspacePathOverride: nil
        )
        let unassignedPayload = BrokerStore.endpointUpdatePayload(unassigned, version: "host-v1", groupVersion: nil)
        #expect(Set(unassignedPayload.keys) == ["expected_version", "ssh_user", "observation_profile", "workspace_path", "server_group_id"])
        #expect(unassignedPayload["server_group_id"] is NSNull)
        #expect(unassignedPayload["workspace_path_override"] == nil)
        #expect(unassignedPayload["workspace_path"] as? String == "/srv/solo")
    }

    @Test func testGroupedUpdateFromRecordDoesNotFreezeEffectiveWorkspacePath() throws {
        let inherited = try #require(EndpointRecord(raw: [
            "id": "node-a1",
            "host": "10.0.0.1",
            "ssh_user": "gpu",
            "server_group_id": "lab-a",
            "workspace_path": "/srv/lab-a",
        ]))
        #expect(inherited.workspacePath == "/srv/lab-a")
        let draft = EndpointUpdateDraft(endpoint: inherited)
        #expect(draft.workspacePath == "/srv/lab-a")
        #expect(draft.includesGroupAssignment)
        let payload = BrokerStore.endpointUpdatePayload(draft, version: "host-v1", groupVersion: nil)
        #expect(payload["server_group_id"] as? String == "lab-a")
        #expect(payload["workspace_path_override"] is NSNull)
        #expect(payload["workspace_path"] == nil)
    }

    @Test func testLegacyEndpointCreatePayloadSendsWorkspacePathAndOmitsOverride() throws {
        let draft = try EndpointDraft(
            host: "gpu.example.test",
            port: 2201,
            sshUser: "collector",
            workspacePath: "/srv/storyboard",
            observationProfile: "linux-nvidia",
            suppliedID: "legacy-node"
        )
        let payload = BrokerStore.endpointCreatePayload(draft)
        #expect(payload["workspace_path"] as? String == "/srv/storyboard")
        #expect(payload["server_group_id"] == nil)
        #expect(payload["workspace_path_override"] == nil)
        #expect(!(Set(payload.keys).contains("workspace_path_override")))
    }

    @Test func testEndpointUpdateDraftFromRecordPreservesAssignment() throws {
        let inherited = try #require(EndpointRecord(raw: [
            "id": "node-a1",
            "host": "10.0.0.1",
            "ssh_user": "gpu",
            "server_group_id": "lab-a",
            "workspace_path": "/srv/lab-a",
        ]))
        let draft = EndpointUpdateDraft(endpoint: inherited)
        #expect(draft.serverGroupID == "lab-a")
        #expect(draft.workspacePathOverride == nil)
        #expect(draft.includesGroupAssignment)
        #expect(draft.workspacePath == "/srv/lab-a")
    }

    @Test func testServerGroupCRUDUsesDocumentedRoutesAndPayloads() async throws {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [GroupRouteURLProtocol.self]
        let mutationSession = URLSession(configuration: configuration)
        var snapshot = BrokerSnapshot(envelope: Self.groupedEnvelope())
        snapshot.snapshotRevision = 102
        let group = try #require(snapshot.serverGroup(id: "lab-a"))
        let store = BrokerStore(
            actorID: "tester",
            refreshTimeoutSeconds: 1,
            refreshIntervalSeconds: 0,
            mutationSession: mutationSession
        )
        GroupRouteURLProtocol.responseData = try JSONSerialization.data(withJSONObject: ["snapshot_revision": 102])
        defer { GroupRouteURLProtocol.reset() }
        store.connectForTesting(
            snapshotClient: GroupRepeatingClient(snapshot),
            serviceInfo: ServiceInfo(schemaVersion: "v1", capabilities: ["server_group_crud"]),
            baseURL: URL(string: "http://broker.test/")!
        )
        try await waitUntil { store.freshness == .fresh && !store.isRefreshing }

        let createRecorder = CompletionRecorder()
        GroupRouteURLProtocol.responseData = try JSONSerialization.data(withJSONObject: [
            "snapshot_revision": 102, "server_group": ["id": "random-id", "version": "v1", "display_name": "Lab C", "workspace_path": "/srv/lab-c"],
        ])
        store.saveServerGroup(try ServerGroupDraft(
            displayName: "Lab C",
            workspacePath: "/srv/lab-c",
            description: "new pool"
        ), editing: nil) { saved, message in
            createRecorder.success = saved?.id == "random-id"
            createRecorder.message = message
        }
        try await waitUntil { createRecorder.success != nil }
        #expect(createRecorder.success == true)
        #expect(GroupRouteURLProtocol.lastRequest?.httpMethod == "POST")
        #expect(GroupRouteURLProtocol.lastRequest?.url?.path == "/api/v2/server-groups")
        let createPayloadBody = try #require(GroupRouteURLProtocol.lastBody)
        let createPayload = try #require(
            try JSONSerialization.jsonObject(with: createPayloadBody) as? [String: Any]
        )
        #expect(createPayload["id"] == nil)
        #expect(createPayload["display_name"] as? String == "Lab C")
        #expect(createPayload["workspace_path"] as? String == "/srv/lab-c")
        #expect(createPayload["environment_notes"] == nil)
        #expect(createPayload["description"] as? String == "new pool")
        #expect(createPayload["environment"] == nil)
        #expect(createPayload["command"] == nil)

        let updateRecorder = CompletionRecorder()
        GroupRouteURLProtocol.responseData = try JSONSerialization.data(withJSONObject: [
            "snapshot_revision": 102, "server_group": ["id": "lab-a", "version": "v2", "display_name": "Lab A2", "workspace_path": "/srv/lab-a2"],
        ])
        store.saveServerGroup(
            try ServerGroupDraft(
                displayName: "Lab A2",
                workspacePath: "/srv/lab-a2",
                description: "updated"
            ), editing: group
        ) { saved, message in
            updateRecorder.success = saved?.version == "v2"
            updateRecorder.message = message
        }
        try await waitUntil { updateRecorder.success != nil }
        #expect(updateRecorder.success == true)
        #expect(GroupRouteURLProtocol.lastRequest?.httpMethod == "PATCH")
        #expect(GroupRouteURLProtocol.lastRequest?.url?.path == "/api/v2/server-groups/lab-a")
        let updatePayloadBody = try #require(GroupRouteURLProtocol.lastBody)
        let updatePayload = try #require(
            try JSONSerialization.jsonObject(with: updatePayloadBody) as? [String: Any]
        )
        #expect(updatePayload["display_name"] as? String == "Lab A2")
        #expect(updatePayload["workspace_path"] as? String == "/srv/lab-a2")
        #expect(updatePayload["id"] == nil)
        #expect(updatePayload["expected_version"] as? String == "version-1")
        #expect(updatePayload["environment_notes"] == nil)

        let deleteRecorder = CompletionRecorder()
        store.deleteServerGroup(group) { success, message in
            deleteRecorder.success = success
            deleteRecorder.message = message
        }
        try await waitUntil { deleteRecorder.success != nil }
        #expect(deleteRecorder.success == true)
        #expect(GroupRouteURLProtocol.lastRequest?.httpMethod == "DELETE")
        #expect(GroupRouteURLProtocol.lastRequest?.url?.query() == "expected_version=version-1")
        #expect(GroupRouteURLProtocol.lastRequest?.url?.path == "/api/v2/server-groups/lab-a")
    }

    @Test func testAddEndpointPayloadIncludesGroupAssignmentAndOverride() async throws {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [GroupRouteURLProtocol.self]
        let mutationSession = URLSession(configuration: configuration)
        var snapshot = BrokerSnapshot(envelope: Self.groupedEnvelope())
        snapshot.snapshotRevision = 102
        let store = BrokerStore(
            actorID: "tester",
            refreshTimeoutSeconds: 1,
            refreshIntervalSeconds: 0,
            mutationSession: mutationSession
        )
        GroupRouteURLProtocol.responseData = try JSONSerialization.data(withJSONObject: ["snapshot_revision": 102, "endpoint": ["id": "registered-id"], "observation": ["verified": true]])
        defer { GroupRouteURLProtocol.reset() }
        store.connectForTesting(
            snapshotClient: GroupRepeatingClient(snapshot),
            serviceInfo: ServiceInfo(schemaVersion: "v1", capabilities: ["instant_claims", "server_group_crud"]),
            baseURL: URL(string: "http://broker.test/")!
        )
        try await waitUntil { store.freshness == .fresh && !store.isRefreshing }

        let groupedRecorder = CompletionRecorder()
        store.addEndpoint(try EndpointDraft(
            host: "gpu.example.test",
            port: 22,
            sshUser: "collector",
            workspacePath: "",
            observationProfile: "linux-nvidia",
            suppliedID: "node-new",
            serverGroupID: "lab-a",
            workspacePathOverride: "/mnt/override"
        )) { success, message in
            groupedRecorder.success = success?.id == "registered-id"
            groupedRecorder.message = message
        }
        try await waitUntil { groupedRecorder.success != nil }
        #expect(groupedRecorder.success == true)
        #expect(GroupRouteURLProtocol.lastRequest?.httpMethod == "POST")
        #expect(GroupRouteURLProtocol.lastRequest?.url?.path == "/api/v2/endpoints")
        let groupedPayloadBody = try #require(GroupRouteURLProtocol.lastBody)
        let groupedPayload = try #require(
            try JSONSerialization.jsonObject(with: groupedPayloadBody) as? [String: Any]
        )
        #expect(groupedPayload["server_group_id"] as? String == "lab-a")
        #expect(groupedPayload["id"] == nil)
        #expect(groupedPayload["group_version"] as? String == "version-1")
        #expect(groupedPayload["workspace_path_override"] as? String == "/mnt/override")
        #expect(groupedPayload["workspace_path"] == nil)

        let inheritRecorder = CompletionRecorder()
        store.addEndpoint(try EndpointDraft(
            host: "gpu.example.test",
            port: 22,
            sshUser: "collector",
            workspacePath: "/srv/lab-a",
            observationProfile: "linux-nvidia",
            suppliedID: "node-inherit",
            serverGroupID: "lab-a"
        )) { success, message in
            inheritRecorder.success = success?.id == "registered-id"
            inheritRecorder.message = message
        }
        try await waitUntil { inheritRecorder.success != nil }
        #expect(inheritRecorder.success == true)
        let inheritPayloadBody = try #require(GroupRouteURLProtocol.lastBody)
        let inheritPayload = try #require(
            try JSONSerialization.jsonObject(with: inheritPayloadBody) as? [String: Any]
        )
        #expect(inheritPayload["server_group_id"] as? String == "lab-a")
        #expect(inheritPayload["workspace_path_override"] is NSNull)
        #expect(inheritPayload["workspace_path"] == nil)

        let legacyRecorder = CompletionRecorder()
        store.addEndpoint(try EndpointDraft(
            host: "gpu.example.test",
            port: 2201,
            sshUser: "collector",
            workspacePath: "/srv/storyboard",
            observationProfile: "linux-nvidia",
            suppliedID: "legacy-node"
        )) { success, message in
            legacyRecorder.success = success?.id == "registered-id"
            legacyRecorder.message = message
        }
        try await waitUntil { legacyRecorder.success != nil }
        #expect(legacyRecorder.success == true)
        let legacyPayloadBody = try #require(GroupRouteURLProtocol.lastBody)
        let legacyPayload = try #require(
            try JSONSerialization.jsonObject(with: legacyPayloadBody) as? [String: Any]
        )
        #expect(legacyPayload["workspace_path"] as? String == "/srv/storyboard")
        #expect(legacyPayload["server_group_id"] == nil)
        #expect(legacyPayload["workspace_path_override"] == nil)
    }

    @Test func testServerGroupCRUDFailsClosedWithoutCapabilityAndStaysReadOnlyInFixtureMode() async throws {
        let snapshot = BrokerSnapshot(envelope: Self.groupedEnvelope())
        let group = try #require(snapshot.serverGroup(id: "lab-a"))
        let advertised = ServiceInfo(schemaVersion: "v1", capabilities: ["endpoint_update"])
        #expect(!(advertised.supportsServerGroupCRUD))
        #expect(!(ServiceInfo(schemaVersion: "v1", capabilities: ["server_groups"]).supportsServerGroupCRUD))
        #expect(ServiceInfo.fixture.supportsServerGroupCRUD)
        #expect(ServiceInfo(schemaVersion: "v1", capabilities: []).supportsServerGroupCRUD)
        #expect(ServiceInfo(schemaVersion: "v1", capabilities: ["server_group_crud"]).supportsServerGroupCRUD)

        let liveStore = BrokerStore(actorID: "tester", refreshTimeoutSeconds: 1, refreshIntervalSeconds: 0)
        liveStore.connectForTesting(
            snapshotClient: GroupRepeatingClient(snapshot),
            serviceInfo: advertised,
            baseURL: URL(string: "http://broker.test/")!
        )
        try await waitUntil { liveStore.freshness == .fresh && !liveStore.isRefreshing }
        #expect(!(liveStore.supportsServerGroupCRUD))

        let createRecorder = CompletionRecorder()
        liveStore.saveServerGroup(try ServerGroupDraft(
            displayName: "Lab C",
            workspacePath: "/srv/lab-c"
        ), editing: nil) { saved, message in
            createRecorder.success = saved?.id == "random-id"
            createRecorder.message = message
        }
        try await waitUntil { createRecorder.success != nil }
        #expect(createRecorder.success == false)
        #expect(createRecorder.message?.contains("创建服务器分组") == true)

        let fixtureStore = BrokerStore(actorID: "tester", refreshTimeoutSeconds: 1, refreshIntervalSeconds: 0)
        fixtureStore.useFixture(snapshot: snapshot)
        #expect(fixtureStore.supportsServerGroupCRUD)
        #expect(!(fixtureStore.allowsMutations))

        let fixtureRecorder = CompletionRecorder()
        fixtureStore.deleteServerGroup(group) { success, message in
            fixtureRecorder.success = success
            fixtureRecorder.message = message
        }
        try await waitUntil { fixtureRecorder.success != nil }
        #expect(fixtureRecorder.success == false)
        #expect(fixtureRecorder.message == "当前为只读测试夹具或尚未连接本机服务，不能执行资源变更。")
    }

    @Test func testGroupedSnapshotChangeIsNotSemanticallyEquivalent() {
        let grouped = BrokerSnapshot(envelope: Self.groupedEnvelope())
        var withoutGroups = grouped
        withoutGroups.serverGroups = []
        #expect(!(grouped.isSemanticallyEquivalentForRefresh(to: withoutGroups)))
    }

    private static func groupedEnvelope() -> [String: Any] {
        [
            "schema_version": "v1",
            "snapshot_revision": 200,
            "server_time": "2026-08-27T00:00:00Z",
            "data": [
                "current": [
                    "summary": ["total_gpus": 0, "total_servers": 4],
                    "server_groups": [
                        [
                            "id": "lab-a",
                            "display_name": "Lab A",
                            "workspace_path": "/srv/lab-a",
                            "version": "version-1",
                            "description": "shared A100 pool",
                        ],
                        [
                            "id": "lab-b",
                            "display_name": "Lab B",
                            "workspace_path": "/srv/lab-b",
                            "environment_notes": "",
                            "description": "",
                        ],
                    ],
                    "endpoints": [
                        [
                            "id": "node-a1",
                            "host": "10.0.0.1",
                            "ssh_user": "gpu",
                            "server_group_id": "lab-a",
                            "workspace_path": "/srv/lab-a",
                        ],
                        [
                            "id": "node-a2",
                            "host": "10.0.0.2",
                            "ssh_user": "gpu",
                            "server_group_id": "lab-a",
                            "workspace_path": "/mnt/override-a2",
                            "workspace_path_override": "/mnt/override-a2",
                        ],
                        [
                            "id": "node-b1",
                            "host": "10.0.0.3",
                            "ssh_user": "gpu",
                            "server_group_id": "lab-b",
                            "workspace_path": "/srv/lab-b",
                        ],
                        [
                            "id": "solo-1",
                            "host": "10.0.0.4",
                            "ssh_user": "gpu",
                            "workspace_path": "/srv/solo",
                            "storage_group": "fixture",
                        ],
                    ],
                    "gpus": [],
                    "leases": [],
                    "data_age_seconds": 1,
                    "freshness_seconds": 30,
                    "admission_boundary": "test",
                ],
                "history": [:],
            ],
        ]
    }

    private static func fixtureSnapshot(named name: String) throws -> BrokerSnapshot {
        let fixturesRoot = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .appendingPathComponent("Fixtures", isDirectory: true)
        let url = try FixtureSnapshots.resolve(name, fixturesRoot: fixturesRoot)
        return try FixtureSnapshots.load(from: url)
    }

    private func waitUntil(
        timeout: TimeInterval = 1.0,
        _ condition: @escaping () -> Bool
    ) async throws {
        let deadline = Date().addingTimeInterval(timeout)
        while !condition() {
            if Date() > deadline {
                Issue.record("Timed out waiting for condition")
                return
            }
            try await Task.sleep(nanoseconds: 5_000_000)
        }
    }
}

@MainActor
private final class CompletionRecorder {
    var success: Bool?
    var message: String?
}

private actor GroupRepeatingClient: BrokerSnapshotClient {
    private let stored: BrokerSnapshot

    init(_ stored: BrokerSnapshot) {
        self.stored = stored
    }

    func snapshot(actorID: String) async throws -> BrokerSnapshot {
        stored
    }
}

private final class GroupRouteURLProtocol: URLProtocol, @unchecked Sendable {
    nonisolated(unsafe) static var responseData: Data?
    nonisolated(unsafe) static var lastRequest: URLRequest?
    nonisolated(unsafe) static var lastBody: Data?
    nonisolated(unsafe) static var statusCode = 200

    private static func drain(_ stream: InputStream?) -> Data? {
        guard let stream else { return nil }
        stream.open()
        defer { stream.close() }
        var data = Data()
        var buffer = [UInt8](repeating: 0, count: 4096)
        while stream.hasBytesAvailable {
            let read = stream.read(&buffer, maxLength: buffer.count)
            if read <= 0 { break }
            data.append(buffer, count: read)
        }
        return data.isEmpty ? nil : data
    }

    override class func canInit(with request: URLRequest) -> Bool {
        true
    }

    override class func canonicalRequest(for request: URLRequest) -> URLRequest {
        request
    }

    override func startLoading() {
        Self.lastRequest = request
        Self.lastBody = request.httpBody ?? Self.drain(request.httpBodyStream)
        let data = Self.responseData ?? Data("{}".utf8)
        let response = HTTPURLResponse(
            url: request.url!,
            statusCode: Self.statusCode,
            httpVersion: nil,
            headerFields: ["Content-Type": "application/json"]
        )!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: data)
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}

    static func reset() {
        responseData = nil
        lastRequest = nil
        lastBody = nil
        statusCode = 200
    }
}
