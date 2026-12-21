import Foundation

/// One line of recent GPU utilization. A nil point is a gap in collection, and
/// a chart breaks there rather than drawing an outage as idle cards.
public struct UtilizationSeries: Equatable, Sendable {
    public let windowSeconds: Int
    public let points: [Double?]

    public init(windowSeconds: Int, points: [Double?]) {
        self.windowSeconds = windowSeconds
        self.points = points
    }

    init?(raw: [String: Any]) {
        guard let window = raw.optionalInt("window_seconds"),
              let rows = raw["points"] as? [[String: Any]] else { return nil }
        windowSeconds = window
        points = rows.map { row in
            guard let percent = row["gpu_utilization_pct"] as? NSNumber else { return nil }
            return percent.doubleValue / 100
        }
    }

    /// The newest reading, nil when nothing recent was collected.
    public var latest: Double? {
        points.last(where: { $0 != nil }) ?? nil
    }

    public var hasData: Bool { latest != nil }

    /// The reading to call current: a value hours old is history, not a figure for now.
    public var current: Double? {
        points.suffix(2).last(where: { $0 != nil }) ?? nil
    }
}

/// Only the server lines are shown beside tasks. Fleet history stays on the server.
public struct UtilizationTrends: Equatable, Sendable {
    public let servers: [String: UtilizationSeries]

    public static let empty = UtilizationTrends(servers: [:])

    public init(servers: [String: UtilizationSeries]) {
        self.servers = servers
    }

    public init?(payload: [String: Any]) {
        guard let rows = payload["servers"] as? [String: [String: Any]] else { return nil }
        servers = rows.compactMapValues(UtilizationSeries.init(raw:))
    }
}
