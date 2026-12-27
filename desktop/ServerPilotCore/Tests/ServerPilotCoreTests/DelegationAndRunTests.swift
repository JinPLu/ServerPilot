import Foundation
import Testing
@testable import ServerPilotCore

struct DelegationAndRunTests {
    @Test func onlyCurrentScopesAndOutstandingReceiptsNeedReview() throws {
        var raw: [String: Any] = [
            "project": "vision", "revision": 1, "state": "cleared", "groups": [], "queued": [],
        ]
        #expect(ProjectDelegation(raw: raw)?.needsReview == false)
        raw["queued"] = [["pending": true], ["pending": false]]
        let revoked = try #require(ProjectDelegation(raw: raw))
        #expect(revoked.needsReview)
        #expect(revoked.pendingCount == 1)
        #expect(revoked.revocation == nil)
        raw["state"] = "expired"
        #expect(ProjectDelegation(raw: raw)?.needsReview == true)
        #expect(ProjectDelegation(raw: raw)?.revocation == nil)
        raw["state"] = "none"
        #expect(ProjectDelegation(raw: raw)?.needsReview == false)
    }

    @Test func revocationTargetsOnlyTheReviewedProjectAndRevision() throws {
        let project = try #require(ProjectDelegation(raw: [
            "project": "vision", "revision": 5, "state": "active", "groups": ["百舸"],
            "max_gpus": 8, "allow_queue": true, "used_gpus": 8, "queued": [],
        ]))
        #expect(project.needsReview)
        #expect(project.usedGPUs == 8)
        #expect(project.groups == ["百舸"])
        let payload = try #require(project.revocation)
        #expect(payload.string("project") == "vision")
        #expect(payload.int("expected_revision") == 5)
        #expect(payload.string("action") == "clear")
        #expect(payload.keys.count == 3)
    }

    @Test func incompleteActiveGrantsCannotBeRevoked() {
        var raw: [String: Any] = [
            "project": "vision", "revision": 5, "state": "active", "groups": ["百舸"], "queued": [],
        ]
        #expect(ProjectDelegation(raw: raw) == nil)
        raw["max_gpus"] = 8
        raw["revision"] = 0
        #expect(ProjectDelegation(raw: raw) == nil)
        raw["revision"] = 4
        raw["expires_at"] = "not-a-timestamp"
        #expect(ProjectDelegation(raw: raw) == nil)
    }

    @Test func jobStateDeterminesWhetherAButtonCanHaveAnEffect() throws {
        var raw: [String: Any] = ["job_id": "run-1", "task": "demo", "project_id": "project", "state": "queued"]
        #expect(JobRecord(raw: raw)?.control == nil)
        raw["version"] = "2"
        raw["delivery"] = "sending"
        raw["offline_ready"] = true
        #expect(JobRecord(raw: raw)?.control == .cancelWaiting)
        #expect(JobRecord(raw: raw)?.offlineReady == false)
        raw["delivery"] = "received"
        #expect(JobRecord(raw: raw)?.offlineReady == true)
        raw["pending_action"] = "replace"
        #expect(JobRecord(raw: raw)?.offlineReady == false)
        #expect(JobRecord(raw: raw)?.control == nil)
        raw.removeValue(forKey: "pending_action")
        raw["state"] = "running"
        raw["control_result"] = "job_changed"
        #expect(JobRecord(raw: raw)?.controlChanged == true)
        #expect(JobRecord(raw: raw)?.control == .stopRunning)
        for state in ["stopping", "starting", "succeeded", "cancelled", "failed", "unknown"] {
            raw["state"] = state
            #expect(JobRecord(raw: raw)?.control == nil)
        }
    }

    @Test func projectWaitReasonTakesPriorityOverCapacity() {
        let raw: [String: Any] = [
            "job_id": "run-1", "task": "demo", "project_id": "project", "state": "queued",
            "wait_reason": "capacity", "blocked_by": "project_quota", "project_change_pending": true,
        ]
        #expect(JobRecord(raw: raw)?.waitingLabel == "已达到项目并发上限")
        #expect(JobRecord(raw: raw)?.projectChangePending == true)
    }

    @MainActor @Test func rotationOnAOnceObservedHostStillRequiresExplicitTrust() throws {
        let key: [String: Any] = [
            "host": "demo.example", "port": 7212, "algorithm": "ssh-ed25519",
            "fingerprint": "SHA256:TEST", "confirmation": "test-challenge", "replacing": true,
        ]
        let result = BrokerStore.registrationOutcome(id: "node", payload: [
            "observation": ["observed": true, "verified": false, "gpu_count": 8, "error_code": "host_key_rejected"],
            "host_key": key,
        ])
        #expect(!result.reachable)
        #expect(!result.message.contains("8"))
        let challenge = try #require(result.hostKey)
        #expect(challenge.replacing)
        #expect(challenge.address == "demo.example:7212")
        #expect(challenge.payload.string("confirmation") == "test-challenge")
        #expect(challenge.payload.int("port") == 7212)
        #expect(challenge.payload.string("fingerprint") == "SHA256:TEST")
        #expect(challenge.payload.string("host") == "demo.example")
        #expect(challenge.payload.keys.count == 4)
    }

    @MainActor @Test func incompleteChallengesOfferOnlyRetry() {
        let result = BrokerStore.registrationOutcome(id: "node", payload: [
            "observation": ["observed": false, "verified": false, "error_code": "host_key_rejected"],
            "host_key_error": ["code": "host_key_unavailable"],
            "host_key": ["host": "demo.example", "fingerprint": "SHA256:incomplete"],
        ])
        #expect(!result.reachable)
        #expect(result.hostKey == nil)
        #expect(result.message.contains("重试"))
    }
}
