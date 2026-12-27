import Foundation

/// One page, owned by the Tasks view. The broker applies the time window,
/// filters and ordering before sending the rows, including their details.
struct JobHistory {
    enum Filter: String, CaseIterable, Sendable {
        case all, succeeded, failed, other
    }

    struct Query: Equatable, Sendable {
        var filter = Filter.all { didSet { number = 1 } }
        var search = "" { didSet { number = 1 } }
        var number = 1

        var items: [URLQueryItem] {
            [
                URLQueryItem(name: "page", value: String(number)),
                URLQueryItem(name: "page_size", value: String(Page.size)),
                URLQueryItem(name: "filter", value: filter.rawValue),
                URLQueryItem(name: "search", value: search.trimmingCharacters(in: .whitespacesAndNewlines)),
            ]
        }
    }

    struct Page: Equatable, Sendable {
        static let size = 15
        let rows: [JobRecord]
        let number: Int
        let total: Int
        let pageCount: Int
        private let counts: [String: Int]

        func count(_ filter: Filter) -> Int { counts[filter.rawValue] ?? 0 }

        init?(payload: [String: Any]) {
            guard let counts = payload["counts"] as? [String: Int],
                  Filter.allCases.allSatisfy({ (counts[$0.rawValue] ?? -1) >= 0 }),
                  let total = payload.optionalInt("total"), total >= 0,
                  let number = payload.optionalInt("page"), number >= 1,
                  payload.optionalInt("page_size") == Page.size,
                  let records = payload["jobs"] as? [[String: Any]], records.count <= Page.size
            else { return nil }
            self.counts = counts
            self.number = number
            self.total = total
            pageCount = total == 0 ? 1 : (total - 1) / Page.size + 1
            rows = records.compactMap(JobRecord.init)
            guard number <= pageCount, rows.count == records.count,
                  rows.count == min(Page.size, total - (number - 1) * Page.size),
                  rows.allSatisfy(\.hasEnded) else { return nil }
        }
    }

    struct Request: Equatable {
        var query: Query
        let refreshedAt: Date
        let retry: Int
    }

    var query = Query() { didSet { if query != oldValue { failed = false } } }
    private(set) var page: Page?
    private(set) var failed = false
    private var loaded: Request?
    private var retry = 0

    var matchesQuery: Bool { loaded?.query == query }
    var needsDebounce: Bool { !query.search.isEmpty && query.search != loaded?.query.search }

    func request(refreshedAt: Date?, windowVisible: Bool = true) -> Request? {
        guard let refreshedAt else { return nil }
        // AppKit can report occlusion during navigation. Only pause background
        // refreshes, never the first load, a page/filter change or a retry.
        if !windowVisible, failed || (loaded?.query == query && loaded?.retry == retry) {
            return nil
        }
        let request = Request(query: query, refreshedAt: refreshedAt, retry: retry)
        return request == loaded ? nil : request
    }

    mutating func retryPage() {
        failed = false
        retry += 1
    }

    mutating func receive(_ response: Page?, for request: Request) {
        guard request.query == query, request.retry == retry else { return }
        guard let response else {
            failed = true
            return
        }
        // Results can age out between clicks. Adopt the server's clamped
        // page without starting a second request for the same rows.
        query.number = response.number
        loaded = Request(query: query, refreshedAt: request.refreshedAt, retry: retry)
        failed = false
        if page != response { page = response }
    }
}
