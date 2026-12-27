import Foundation

/// Refreshing alone cannot resolve the outcome of an action. A successful
/// action may be dismissed when the person leaves its page.
public struct Feedback: Equatable, Sendable, Identifiable {
    public enum Kind: Equatable, Sendable {
        case success
        /// Nothing went wrong, but it did not happen. Comes with a next step.
        case refused
        case failure
        case pending
    }

    public let id = UUID()
    public let kind: Kind
    public let message: String

    public init(_ kind: Kind, _ message: String) {
        self.kind = kind
        self.message = message
    }

    public static func == (lhs: Feedback, rhs: Feedback) -> Bool {
        lhs.kind == rhs.kind && lhs.message == rhs.message
    }
}

public struct PulseRecord: Equatable, Sendable {
    public let version: String
    public let revision: Int

    public init?(_ payload: [String: Any]) {
        guard let version = payload["version"] as? String,
              let revision = payload["revision"] as? Int else { return nil }
        self.version = version
        self.revision = revision
    }
}
