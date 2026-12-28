import Combine
import Foundation

public enum BrokerRefreshFreshness: Equatable, Sendable {
    case waiting
    case fresh
    case stale
    case failed
}

public enum BrokerRefreshError: LocalizedError, Equatable, Sendable {
    case missingClient
    case timeout
    case invalidSnapshot
    case serviceRejected(Int)
    case snapshotRevisionBehind(required: Int, received: Int?)

    public var errorDescription: String? {
        switch self {
        case .missingClient:
            return "本机服务尚未连接。"
        case .timeout:
            return "资源刷新超时。"
        case .invalidSnapshot:
            return "本机服务返回了无法读取的资源快照。"
        case .serviceRejected(let status):
            return "本机服务拒绝了资源刷新（HTTP \(status)）。"
        case .snapshotRevisionBehind(let required, let received):
            let receivedLabel = received.map(String.init) ?? "未知"
            return "本机服务返回了旧资源快照（\(receivedLabel)，需要至少 \(required)）。请稍后刷新。"
        }
    }
}

public protocol BrokerSnapshotClient: AnyObject, Sendable {
    func snapshot(actorID: String) async throws -> BrokerSnapshot
}

public protocol BrokerEndpointTelemetryHistoryClient: AnyObject, Sendable {
    func history(endpointID: String, range: EndpointTelemetryRange, actorID: String) async throws -> EndpointTelemetryHistory
}

public final class URLSessionBrokerSnapshotClient: BrokerSnapshotClient {
    private let baseURL: URL
    private let session: URLSession

    public init(baseURL: URL, session: URLSession = .shared) {
        self.baseURL = baseURL
        self.session = session
    }

    public func snapshot(actorID: String) async throws -> BrokerSnapshot {
        let stateURL = baseURL.appendingPathComponent("api/v2/state")
            .appending(queryItems: [URLQueryItem(name: "include_history", value: "false")])
        var request = URLRequest(url: stateURL)
        request.timeoutInterval = 6
        request.setValue(actorID, forHTTPHeaderField: "X-ServerPilot-Actor")
        let (data, response) = try await session.data(for: request)
        guard let response = response as? HTTPURLResponse else {
            throw BrokerRefreshError.invalidSnapshot
        }
        guard (200..<300).contains(response.statusCode) else {
            throw BrokerRefreshError.serviceRejected(response.statusCode)
        }
        guard
            let object = try? JSONSerialization.jsonObject(with: data),
            let envelope = object as? [String: Any],
            let stateData = envelope["data"] as? [String: Any],
            stateData["current"] is [String: Any],
            stateData["history"] is [String: Any]
        else {
            throw BrokerRefreshError.invalidSnapshot
        }
        return BrokerSnapshot(envelope: envelope)
    }
}

public final class URLSessionEndpointTelemetryHistoryClient: BrokerEndpointTelemetryHistoryClient {
    private let baseURL: URL
    private let session: URLSession

    public init(baseURL: URL, session: URLSession = .shared) {
        self.baseURL = baseURL
        self.session = session
    }

    public func history(
        endpointID: String,
        range: EndpointTelemetryRange,
        actorID: String
    ) async throws -> EndpointTelemetryHistory {
        let endpointURL = baseURL
            .appendingPathComponent("api/v2/endpoints")
            .appendingPathComponent(endpointID)
            .appendingPathComponent("history")
        var components = URLComponents(url: endpointURL, resolvingAgainstBaseURL: false)
        components?.queryItems = [
            URLQueryItem(name: "window_seconds", value: String(range.windowSeconds)),
            URLQueryItem(name: "points", value: "120"),
        ]
        guard let url = components?.url else { throw BrokerRefreshError.invalidSnapshot }
        var request = URLRequest(url: url)
        request.timeoutInterval = 6
        request.setValue(actorID, forHTTPHeaderField: "X-ServerPilot-Actor")
        let (data, response) = try await session.data(for: request)
        guard let response = response as? HTTPURLResponse else {
            throw BrokerRefreshError.invalidSnapshot
        }
        guard (200..<300).contains(response.statusCode) else {
            throw BrokerRefreshError.serviceRejected(response.statusCode)
        }
        guard
            let object = try? JSONSerialization.jsonObject(with: data),
            let envelope = object as? [String: Any]
        else {
            throw BrokerRefreshError.invalidSnapshot
        }
        return EndpointTelemetryHistory(endpointID: endpointID, range: range, envelope: envelope)
    }
}

@MainActor
public final class BrokerStore: ObservableObject {
    private struct EndpointTelemetryHistoryCacheKey: Hashable {
        let endpointID: String
        let range: EndpointTelemetryRange
    }

    private struct CachedEndpointTelemetryHistory {
        let history: EndpointTelemetryHistory
        let fetchedAt: Date
    }

    @Published public private(set) var snapshot = BrokerSnapshot.empty
    @Published public private(set) var lastGoodSnapshot: BrokerSnapshot?
    @Published public private(set) var freshness: BrokerRefreshFreshness = .waiting
    @Published public private(set) var isConnected = false
    @Published public private(set) var isRefreshing = false
    @Published public private(set) var collectingGroups: Set<String> = []
    @Published public private(set) var lastUpdated: Date?
    @Published public private(set) var serviceInfo: ServiceInfo?
    @Published public private(set) var observationProfiles: [ObservationProfileRecord] = ObservationProfileRecord.serverCatalogFallback
    @Published public private(set) var collectorSettings: CollectorSettingsRecord?
    @Published public private(set) var collectorSettingsLoading = false
    @Published public private(set) var mcpEntry: MCPEntryRecord?
    @Published public private(set) var mcpEntryLoading = false
    @Published public private(set) var mutatingEndpointIDs: Set<String> = []
    @Published public private(set) var releasingLeaseIDs: Set<String> = []
    @Published public private(set) var cancellingJobIDs: Set<String> = []
    private var pendingJobFeedback: (feedbackID: UUID, jobID: String)?
    @Published public private(set) var endpointTelemetryHistory: [String: EndpointTelemetryHistory] = [:]
    @Published public private(set) var endpointTelemetryHistoryLoading: Set<String> = []
    @Published public private(set) var endpointTelemetryHistoryErrors: [String: String] = [:]
    @Published public var actorID: String
    @Published public var notice: String? {
        didSet {
            if let notice { feedback = Feedback(.success, notice) }
        }
    }
    @Published public var errorMessage: String? {
        didSet {
            if let errorMessage, !refreshOwnsError { feedback = Feedback(.failure, errorMessage) }
        }
    }
    @Published public var feedback: Feedback?
    @Published public private(set) var utilizationTrends = UtilizationTrends.empty
    /// How often to ask whether anything changed: quickly while someone is
    /// looking, slowly from the menu bar.  Coming back into view catches up at once.
    @Published public var windowVisible = true {
        didSet {
            if windowVisible, !oldValue { requestRefresh() }
        }
    }

    private var baseURL: URL?
    private var snapshotClient: BrokerSnapshotClient?
    private var endpointTelemetryHistoryClient: BrokerEndpointTelemetryHistoryClient?
    private var periodicRefreshTask: Task<Void, Never>?
    private var activeRefreshTask: Task<Void, Never>?
    private var endpointTelemetryHistoryTasks: [EndpointTelemetryHistoryCacheKey: Task<Void, Never>] = [:]
    private var endpointTelemetryHistoryGenerations: [EndpointTelemetryHistoryCacheKey: UInt64] = [:]
    private var endpointTelemetryHistoryCache: [EndpointTelemetryHistoryCacheKey: CachedEndpointTelemetryHistory] = [:]
    private var endpointTelemetryHistoryCacheRecency: [EndpointTelemetryHistoryCacheKey] = []
    private var activeEndpointTelemetryHistoryKey: EndpointTelemetryHistoryCacheKey?
    private var pendingRefresh = false
    private var pulseTask: Task<Void, Never>?
    private var lastPulse: PulseRecord?
    private var lastRefreshStartedAt: Date?
    private var consecutiveRefreshFailures = 0
    /// True while `errorMessage` describes a refresh, the one kind of error a
    /// later successful refresh may clear.
    private var refreshOwnsError = false
    private var refreshGeneration: UInt64 = 0
    private var discardedRefreshGeneration: UInt64?
    private var minimumRequiredSnapshotRevision: Int?
    private let refreshTimeoutSeconds: TimeInterval
    private let refreshIntervalSeconds: TimeInterval
    private let dateProvider: () -> Date
    private let mutationSession: URLSession

    private static let failuresBeforeStale = 2
    private static let pulseIntervalVisibleSeconds: TimeInterval = 3
    private static let pulseIntervalHiddenSeconds: TimeInterval = 15
    private static let refreshSpacingHiddenSeconds: TimeInterval = 60
    /// The lines move a bucket at a time, every few minutes at the finest.
    private static let endpointTelemetryHistoryCacheMaximumAge: TimeInterval = 30
    private static let endpointTelemetryHistoryCacheLimit = 12

    public init(
        actorID: String? = nil,
        refreshTimeoutSeconds: TimeInterval = 6,
        refreshIntervalSeconds: TimeInterval = 12,
        dateProvider: @escaping () -> Date = Date.init,
        mutationSession: URLSession = .shared
    ) {
        self.actorID = actorID ?? UserDefaults.standard.string(forKey: "serverPilotActorID") ?? "human"
        self.refreshTimeoutSeconds = refreshTimeoutSeconds
        self.refreshIntervalSeconds = refreshIntervalSeconds
        self.dateProvider = dateProvider
        self.mutationSession = mutationSession
    }

    deinit {
        periodicRefreshTask?.cancel()
        pulseTask?.cancel()
        activeRefreshTask?.cancel()
        endpointTelemetryHistoryTasks.values.forEach { $0.cancel() }
    }

    public var supportsEndpointUpdate: Bool {
        serviceInfo?.supportsEndpointUpdate == true
    }

    public var supportsEndpointDelete: Bool {
        serviceInfo?.supportsEndpointDelete == true
    }

    public var supportsEndpointTelemetryHistory: Bool {
        serviceInfo?.supportsEndpointTelemetryHistory == true && endpointTelemetryHistoryClient != nil
    }

    public var supportsEndpointKeepalive: Bool {
        serviceInfo?.supportsEndpointKeepalive == true
    }

    public var supportsEndpointConflictCleanup: Bool {
        serviceInfo?.supportsEndpointConflictCleanup == true
    }

    public var supportsOperatorLeaseRelease: Bool {
        serviceInfo?.supportsOperatorLeaseRelease == true
    }

    public var supportsCollectorSettings: Bool {
        serviceInfo?.supportsCollectorSettings == true
    }

    public var supportsMcpEntry: Bool {
        serviceInfo?.supportsMcpEntry == true
    }

    public var supportsServerGroupCRUD: Bool {
        serviceInfo?.supportsServerGroupCRUD == true
    }

    public var canUpdateCollectorSettings: Bool {
        supportsCollectorSettings && baseURL != nil && allowsMutations
    }

    public var serviceAddress: String {
        baseURL?.absoluteString.trimmingCharacters(in: CharacterSet(charactersIn: "/")) ?? "—"
    }

    public var allowsMutations: Bool {
        baseURL != nil && isConnected && freshness == .fresh
    }

    public var allowsEndpointLifecycleMutations: Bool {
        baseURL != nil && isConnected
    }

    public var canRefresh: Bool {
        snapshotClient != nil
    }

    public var mutationUnavailableReason: String {
        if baseURL == nil {
            return "当前为只读测试夹具或尚未连接本机服务，不能执行资源变更。"
        }
        if !isConnected {
            return "本机服务连接已中断，不能基于旧数据执行资源变更。请先刷新重试。"
        }
        return "资源尚未更新，请刷新后重试。"
    }

    public var endpointLifecycleMutationUnavailableReason: String {
        if baseURL == nil {
            return "当前为只读测试夹具或尚未连接本机服务，不能修改服务器。"
        }
        return "本机服务连接已中断，暂时不能修改服务器。请先刷新重试。"
    }

    public func connect(to baseURL: URL, serviceInfo: ServiceInfo) {
        self.baseURL = baseURL
        configureSnapshotClient(
            URLSessionBrokerSnapshotClient(baseURL: baseURL),
            endpointTelemetryHistoryClient: serviceInfo.supportsEndpointTelemetryHistory
                ? URLSessionEndpointTelemetryHistoryClient(baseURL: baseURL)
                : nil,
            serviceInfo: serviceInfo,
            startPeriodicRefresh: true
        )
    }

    public func connectForTesting(
        snapshotClient: BrokerSnapshotClient,
        endpointTelemetryHistoryClient: BrokerEndpointTelemetryHistoryClient? = nil,
        serviceInfo: ServiceInfo = .fixture,
        baseURL: URL? = nil,
        startPeriodicRefresh: Bool = false
    ) {
        self.baseURL = baseURL
        configureSnapshotClient(
            snapshotClient,
            endpointTelemetryHistoryClient: endpointTelemetryHistoryClient,
            serviceInfo: serviceInfo,
            startPeriodicRefresh: startPeriodicRefresh
        )
    }

    public func useFixture(
        snapshot: BrokerSnapshot,
        serviceInfo: ServiceInfo = .fixture,
        endpointTelemetryHistoryClient: BrokerEndpointTelemetryHistoryClient? = nil,
        utilizationTrends: UtilizationTrends = .empty
    ) {
        invalidateRefreshWork()
        invalidateEndpointTelemetryHistoryWork()
        self.endpointTelemetryHistoryClient = endpointTelemetryHistoryClient
        self.utilizationTrends = utilizationTrends
        self.snapshot = snapshot
        self.lastGoodSnapshot = snapshot
        // A fixture can contain offline endpoints, but the fixture itself was
        // loaded successfully. Endpoint monitoring state is represented by
        // each endpoint/GPU rather than by the control-plane connection.
        self.freshness = .fresh
        self.isConnected = true
        self.isRefreshing = false
        self.lastUpdated = dateProvider()
        self.serviceInfo = serviceInfo
        self.collectorSettings = serviceInfo.supportsCollectorSettings
            ? CollectorSettingsRecord(raw: [
                "interval_seconds": 10,
                "stale_after_seconds": 30,
                "allowed_intervals": [5, 10, 30],
            ])
            : nil
        self.mcpEntry = nil
        self.mcpEntryLoading = false
        self.errorMessage = nil
        self.notice = "正在使用桌面测试夹具。"
    }

    public func endpointTelemetryHistory(
        endpointID: String,
        range: EndpointTelemetryRange
    ) -> EndpointTelemetryHistory? {
        let history = endpointTelemetryHistory[endpointID]
        return history?.range == range ? history : nil
    }

    public func requestEndpointTelemetryHistory(endpointID: String, range: EndpointTelemetryRange) {
        guard serviceInfo?.supportsEndpointTelemetryHistory == true else {
            endpointTelemetryHistoryErrors[endpointID] = "当前本机服务未提供资源历史能力。"
            endpointTelemetryHistoryLoading.remove(endpointID)
            return
        }
        guard let endpointTelemetryHistoryClient else {
            endpointTelemetryHistoryErrors[endpointID] = "资源历史客户端尚未连接。"
            endpointTelemetryHistoryLoading.remove(endpointID)
            return
        }
        let key = EndpointTelemetryHistoryCacheKey(endpointID: endpointID, range: range)
        cancelInactiveEndpointTelemetryHistoryRequests(keeping: key)
        if let cachedHistory = cachedEndpointTelemetryHistory(for: key) {
            activeEndpointTelemetryHistoryKey = key
            presentEndpointTelemetryHistory(cachedHistory, for: key)
            activeEndpointTelemetryHistoryKey = nil
            return
        }
        guard endpointTelemetryHistoryTasks[key] == nil else { return }

        let generation = (endpointTelemetryHistoryGenerations[key] ?? 0) &+ 1
        endpointTelemetryHistoryGenerations[key] = generation
        activeEndpointTelemetryHistoryKey = key
        endpointTelemetryHistoryLoading.insert(endpointID)
        endpointTelemetryHistoryErrors[endpointID] = nil
        let actorID = self.actorID
        endpointTelemetryHistoryTasks[key] = Task { [weak self] in
            let result: Result<EndpointTelemetryHistory, Error>
            do {
                result = .success(try await endpointTelemetryHistoryClient.history(
                    endpointID: endpointID,
                    range: range,
                    actorID: actorID
                ))
            } catch {
                result = .failure(error)
            }
            self?.completeEndpointTelemetryHistory(
                result,
                for: key,
                generation: generation
            )
        }
    }

    public func reload() {
        requestRefresh()
    }

    public func refreshGroup(_ groupID: String) {
        guard let baseURL, canRefresh else { return }
        let url = baseURL.appendingPathComponent("api/v2/collector/refresh")
            .appending(queryItems: [URLQueryItem(name: "group_id", value: groupID)])
        guard collectingGroups.insert(groupID).inserted else { return }
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.timeoutInterval = 60
        request.setValue(actorID, forHTTPHeaderField: "X-ServerPilot-Actor")
        request.setValue(UUID().uuidString, forHTTPHeaderField: "Idempotency-Key")
        Task {
            defer {
                collectingGroups.remove(groupID)
                reload()
            }
            do {
                let (_, response) = try await mutationSession.data(for: request)
                guard (response as? HTTPURLResponse)?.statusCode == 200 else {
                    throw URLError(.badServerResponse)
                }
            } catch {
                feedback = Feedback(.failure, "未能确认分组采集结果，请检查本机服务后重试。")
            }
        }
    }

    public func requestCollectorSettings() {
        guard !collectorSettingsLoading else { return }
        guard supportsCollectorSettings else {
            collectorSettings = nil
            collectorSettingsLoading = false
            return
        }
        // Deterministic fixtures already carry an in-memory value and have no
        // REST endpoint. Keep the setting visible but read-only in that mode.
        guard let url = baseURL?.appendingPathComponent("api/v2/settings/collector")
        else {
            collectorSettingsLoading = false
            return
        }
        collectorSettingsLoading = true
        var request = URLRequest(url: url)
        request.timeoutInterval = 6
        request.setValue(actorID, forHTTPHeaderField: "X-ServerPilot-Actor")
        mutationSession.dataTask(with: request) { [weak self] data, response, error in
            Task { @MainActor in
                guard let self else { return }
                self.collectorSettingsLoading = false
                guard error == nil,
                      let response = response as? HTTPURLResponse,
                      (200..<300).contains(response.statusCode),
                      let raw = self.apiPayload(from: data),
                      let settings = CollectorSettingsRecord(raw: raw)
                else {
                    self.collectorSettings = nil
                    return
                }
                self.collectorSettings = settings
            }
        }.resume()
    }

    public func requestMcpEntry() {
        guard !mcpEntryLoading else { return }
        guard supportsMcpEntry else {
            mcpEntry = nil
            mcpEntryLoading = false
            return
        }
        guard let url = baseURL?.appendingPathComponent("api/v2/mcp-entry") else {
            mcpEntryLoading = false
            return
        }
        mcpEntryLoading = true
        var request = URLRequest(url: url)
        request.timeoutInterval = 6
        request.setValue(actorID, forHTTPHeaderField: "X-ServerPilot-Actor")
        mutationSession.dataTask(with: request) { [weak self] data, response, error in
            Task { @MainActor in
                guard let self else { return }
                self.mcpEntryLoading = false
                guard error == nil,
                      let response = response as? HTTPURLResponse,
                      (200..<300).contains(response.statusCode),
                      let raw = self.apiPayload(from: data),
                      let entry = MCPEntryRecord(raw: raw)
                else {
                    self.mcpEntry = nil
                    return
                }
                self.mcpEntry = entry
            }
        }.resume()
    }

    public func updateCollectorInterval(
        _ intervalSeconds: Int,
        completion: @escaping @MainActor @Sendable (Bool, String?) -> Void
    ) {
        guard canUpdateCollectorSettings else {
            let message = "当前版本不支持修改数据采集间隔。"
            errorMessage = message
            completion(false, message)
            return
        }
        collectorSettingsLoading = true
        performMutationWithPayload(
            path: "api/v2/settings/collector",
            method: "PATCH",
            payload: ["interval_seconds": intervalSeconds]
        ) { [weak self] payload, error in
            guard let self else { return }
            self.collectorSettingsLoading = false
            if let error {
                completion(false, error)
                return
            }
            guard let raw = payload?["settings"] as? [String: Any],
                  let settings = CollectorSettingsRecord(raw: raw)
            else {
                let message = "本机服务未返回有效的数据更新设置。"
                self.errorMessage = message
                completion(false, message)
                return
            }
            self.collectorSettings = settings
            self.errorMessage = nil
            self.reload()
            completion(true, nil)
        }
    }

    /// Connecting runs the provider's own login, which can take a minute: one
    /// request at a time per server, and its outcome said when it lands. A
    /// failed connect comes back as HTTP 200 with `action_required`, which the
    /// app used to drop without a word.
    public func setConnection(_ endpoint: EndpointRecord, enabled: Bool) {
        guard !mutatingEndpointIDs.contains(endpoint.id) else {
            errorMessage = "这台服务器的连接正在处理，请稍候。"
            return
        }
        mutatingEndpointIDs.insert(endpoint.id)
        notice = enabled ? "正在连接 \(endpoint.connectionAddress)…" : "正在断开 \(endpoint.connectionAddress)…"
        performMutationWithPayload(
            path: "api/v2/endpoints/\(endpoint.id)/connection", method: "PUT", payload: ["enabled": enabled]
        ) { [weak self] payload, error in
            guard let self else { return }
            self.mutatingEndpointIDs.remove(endpoint.id)
            self.notice = nil
            if let error {
                self.errorMessage = error
            } else if let connection = payload?["data"] as? [String: Any] {
                switch connection.string("state") {
                case "connected":
                    self.notice = "已连接 \(endpoint.connectionAddress)。"
                case "disconnected":
                    self.notice = "已断开 \(endpoint.connectionAddress)。"
                default:
                    self.errorMessage = connection.string("message") ?? "连接没有成功，请检查后重试。"
                }
            }
            self.reload()
        }
    }

    func addEndpoint(
        _ draft: EndpointDraft,
        completion: @escaping @MainActor @Sendable (RegistrationOutcome?, String?) -> Void
    ) {
        var payload = Self.endpointCreatePayload(draft)
        payload["group_version"] = draft.serverGroupID.flatMap { snapshot.serverGroup(id: $0)?.version }
        performObservation(path: "api/v2/endpoints", payload: payload, id: nil, completion: completion)
    }

    func pendingHostKey(for endpoint: EndpointRecord) async -> HostKey? {
        guard endpoint.monitorErrorCode == "host_key_rejected",
              let version = endpoint.version,
              let reply = await requestJSON(path: "api/v2/endpoints/\(endpoint.id)/host-key"),
              reply.string("version") == version,
              let raw = reply["host_key"] as? [String: Any], let key = HostKey(raw),
              key.host == endpoint.host, key.port == endpoint.port else { return nil }
        return key
    }

    func verifyEndpoint(
        id: String, trusting key: HostKey? = nil,
        completion: @escaping @MainActor @Sendable (RegistrationOutcome?, String?) -> Void
    ) {
        guard mutatingEndpointIDs.insert(id).inserted else {
            completion(nil, "这台服务器正在更新，请稍候。")
            return
        }
        let action = key == nil ? "verify" : "trust"
        performObservation(path: "api/v2/endpoints/\(id)/\(action)", payload: key?.payload ?? [:], id: id) { [weak self] result, error in
            self?.mutatingEndpointIDs.remove(id)
            completion(result, error)
        }
    }

    private func performObservation(
        path: String, payload: [String: Any], id: String?,
        completion: @escaping @MainActor @Sendable (RegistrationOutcome?, String?) -> Void
    ) {
        performMutationWithPayload(path: path, payload: payload) { [weak self] result, error in
            guard let self else { return }
            defer { self.reload() }
            if let error {
                completion(nil, error)
                return
            }
            guard let endpoint = result?["endpoint"] as? [String: Any],
                  let endpointID = endpoint.string("id"), !endpointID.isEmpty,
                  id == nil || id == endpointID else {
                completion(nil, "尚未确认登记结果，请刷新查看。")
                return
            }
            let outcome = Self.registrationOutcome(id: endpointID, payload: result)
            self.errorMessage = nil
            if outcome.reachable {
                self.feedback = Feedback(.success, outcome.message)
            }
            completion(outcome, nil)
        }
    }

    struct HostKey: Sendable, Equatable {
        let host: String
        let port: Int
        let algorithm: String
        let fingerprint: String
        let confirmation: String
        let replacing: Bool

        init?(_ raw: [String: Any]) {
            guard let host = raw.string("host"), let port = raw.optionalInt("port"),
                  let algorithm = raw.string("algorithm"),
                  let fingerprint = raw.string("fingerprint"), fingerprint.hasPrefix("SHA256:"),
                  let confirmation = raw.string("confirmation"), !confirmation.isEmpty else { return nil }
            self.host = host
            self.port = port
            self.algorithm = algorithm
            self.fingerprint = fingerprint
            self.confirmation = confirmation
            self.replacing = raw.bool("replacing", default: false)
        }

        var address: String {
            // This is an SSH address, so the port must never use grouping separators.
            let name = host.contains(":") ? "[\(host)]" : host
            return "\(name):\(port)"
        }

        var payload: [String: Any] {
            ["host": host, "port": port, "fingerprint": fingerprint, "confirmation": confirmation]
        }
    }

    struct RegistrationOutcome: Sendable {
        let id: String
        let reachable: Bool
        let message: String
        let hostKey: HostKey?
    }

    static func registrationOutcome(id: String, payload: [String: Any]?) -> RegistrationOutcome {
        let observation = payload?["observation"] as? [String: Any]
        let observed = observation?.bool("verified", default: false) == true
        let count = observation?.int("gpu_count") ?? 0
        let key = (payload?["host_key"] as? [String: Any]).flatMap(HostKey.init)
        let message: String
        if !observed, let issue = payload?["host_key_error"] as? [String: Any] {
            message = issue.string("code") == "host_key_conflict"
                ? "本机密钥记录存在冲突，请让 Agent 协助核对。"
                : "暂时无法读取主机指纹，请稍后重试。"
        } else if !observed {
            let reason = EndpointRecord.causeText(for: observation?.string("error_code"))
            message = key == nil ? (reason ?? "还没有连上服务器，请稍后重试。")
                : (key?.replacing == true ? "主机指纹已变更，请重新核对。" : "等待核对主机指纹。")
        } else if count > 0 {
            let available = observation?.optionalInt("available_gpu_count")
            message = "已连上服务器，发现 \(count) 张 GPU" + (available.map { "，可申请 \($0) 张。" } ?? "。")
        } else if observation?.string("resource_kind") == "cpu_only" {
            message = "已连上服务器，识别为纯 CPU 节点。"
        } else {
            message = "已连接，暂未发现 GPU。请让 Agent 核对观测方式。"
        }
        return RegistrationOutcome(id: id, reachable: observed, message: message, hostKey: observed ? nil : key)
    }

    public func clearEmptyConflictedLease(
        endpointID: String,
        leaseID: String,
        completion: @escaping @MainActor @Sendable (Bool, String?) -> Void
    ) {
        guard supportsEndpointConflictCleanup else {
            let message = endpointCompatibilityMessage("归还空闲占用", capability: "endpoint_conflict_cleanup")
            errorMessage = message
            completion(false, message)
            return
        }
        guard allowsEndpointLifecycleMutations else {
            let message = endpointLifecycleMutationUnavailableReason
            errorMessage = message
            completion(false, message)
            return
        }
        guard !mutatingEndpointIDs.contains(endpointID) else {
            let message = "这台服务器的设置正在更新，请稍候。"
            errorMessage = message
            completion(false, message)
            return
        }
        mutatingEndpointIDs.insert(endpointID)
        performMutationWithPayload(
            path: "api/v2/endpoints/\(endpointID)/leases/\(leaseID)/release-empty",
            method: "POST",
            payload: [:]
        ) { [weak self] _, error in
            guard let self else { return }
            self.mutatingEndpointIDs.remove(endpointID)
            if let error {
                completion(false, error)
                return
            }
            self.notice = "已提交归还空闲占用，正在确认 GPU 状态。"
            self.errorMessage = nil
            self.reload()
            completion(true, nil)
        }
    }

    public struct EndpointRemovalResult: Sendable {
        public struct Failure: Sendable {
            public let endpointID: String
            public let message: String
        }

        public let removedIDs: [String]
        public let failures: [Failure]

        /// One failure reads as its own message; several name each endpoint.
        public var failureSummary: String? {
            guard !failures.isEmpty else { return nil }
            if failures.count == 1 && removedIDs.isEmpty { return failures[0].message }
            let lines = failures.map { "\($0.endpointID)：\($0.message)" }.joined(separator: "\n")
            return "\(failures.count) 台服务器未移除：\n\(lines)"
        }
    }

    /// Removes the endpoints one after another and reloads once at the end.
    /// A failure on one endpoint does not stop the rest; the result names
    /// every endpoint that stayed and why.
    public func deleteEndpoints(
        _ endpoints: [EndpointRecord],
        completion: @escaping @MainActor @Sendable (EndpointRemovalResult) -> Void
    ) {
        let refusal: String?
        if !supportsEndpointDelete {
            refusal = endpointCompatibilityMessage("删除服务器", capability: "endpoint_delete")
        } else if !allowsEndpointLifecycleMutations {
            refusal = endpointLifecycleMutationUnavailableReason
        } else if endpoints.contains(where: { mutatingEndpointIDs.contains($0.id) }) {
            refusal = "所选服务器中有设置正在更新，请稍候。"
        } else {
            refusal = nil
        }
        if let refusal {
            errorMessage = refusal
            completion(EndpointRemovalResult(
                removedIDs: [],
                failures: endpoints.map { EndpointRemovalResult.Failure(endpointID: $0.id, message: refusal) }
            ))
            return
        }
        mutatingEndpointIDs.formUnion(endpoints.map(\.id))
        removeEndpoints(endpoints[...], removedIDs: [], failures: [], completion: completion)
    }

    private func removeEndpoints(
        _ remaining: ArraySlice<EndpointRecord>,
        removedIDs: [String],
        failures: [EndpointRemovalResult.Failure],
        completion: @escaping @MainActor @Sendable (EndpointRemovalResult) -> Void
    ) {
        guard let endpoint = remaining.first else {
            let result = EndpointRemovalResult(removedIDs: removedIDs, failures: failures)
            if let summary = result.failureSummary {
                errorMessage = summary
            } else {
                errorMessage = nil
                notice = removedIDs.count == 1
                    ? "已从本机控制面移除 \(removedIDs[0])。"
                    : "已从本机控制面移除 \(removedIDs.count) 台服务器。"
            }
            if !removedIDs.isEmpty { reload() }
            completion(result)
            return
        }
        performMutationWithPayload(
            path: "api/v2/endpoints/\(endpoint.id)",
            method: "DELETE",
            expectedVersion: endpoint.version,
            payload: [:]
        ) { [weak self] _, error in
            guard let self else { return }
            self.mutatingEndpointIDs.remove(endpoint.id)
            self.removeEndpoints(
                remaining.dropFirst(),
                removedIDs: error == nil ? removedIDs + [endpoint.id] : removedIDs,
                failures: error.map { failures + [EndpointRemovalResult.Failure(endpointID: endpoint.id, message: $0)] } ?? failures,
                completion: completion
            )
        }
    }

    public func updateEndpoint(
        _ endpoint: EndpointRecord,
        draft: EndpointUpdateDraft,
        completion: @escaping @MainActor @Sendable (Bool, String?) -> Void
    ) {
        guard supportsEndpointUpdate else {
            let message = endpointCompatibilityMessage("更新服务器设置", capability: "endpoint_update")
            errorMessage = message
            completion(false, message)
            return
        }
        performEndpointMutation(
            endpoint,
            path: "api/v2/endpoints/\(endpoint.id)",
            method: "PATCH",
            payload: Self.endpointUpdatePayload(draft, version: endpoint.version, groupVersion: draft.serverGroupID.flatMap { snapshot.serverGroup(id: $0)?.version }),
            successMessage: "已更新服务器设置，正在确认状态。",
            completion: completion
        )
    }

    /// Moves servers into a group or out of one, a request each and one after
    /// another, then reloads once.  A server that refuses keeps its place and
    /// is answered by name; the rest still move.
    public func moveServers(
        _ moves: [ServerMove],
        completion: @escaping @MainActor @Sendable ([ServerMoveFailure]) -> Void
    ) {
        let refusal: String? = if !supportsEndpointUpdate {
            endpointCompatibilityMessage("更新服务器设置", capability: "endpoint_update")
        } else if !allowsEndpointLifecycleMutations {
            endpointLifecycleMutationUnavailableReason
        } else {
            nil
        }
        if let refusal {
            completion(moves.map { ServerMoveFailure(endpointName: $0.endpoint.connectionAddress, message: refusal) })
            return
        }
        moveNext(moves[...], failures: [], completion: completion)
    }

    private func moveNext(
        _ remaining: ArraySlice<ServerMove>,
        failures: [ServerMoveFailure],
        completion: @escaping @MainActor @Sendable ([ServerMoveFailure]) -> Void
    ) {
        guard let move = remaining.first else {
            errorMessage = nil
            if failures.isEmpty { notice = "已更新服务器所在的组，正在确认状态。" }
            reload()
            completion(failures)
            return
        }
        guard !mutatingEndpointIDs.contains(move.endpoint.id) else {
            let failure = ServerMoveFailure(endpointName: move.endpoint.connectionAddress, message: "这台服务器的设置正在更新，请稍候。")
            moveNext(remaining.dropFirst(), failures: failures + [failure], completion: completion)
            return
        }
        mutatingEndpointIDs.insert(move.endpoint.id)
        performMutationWithPayload(
            path: "api/v2/endpoints/\(move.endpoint.id)",
            method: "PATCH",
            payload: Self.endpointUpdatePayload(move.draft, version: move.endpoint.version, groupVersion: move.groupVersion)
        ) { [weak self] _, error in
            guard let self else { return }
            self.mutatingEndpointIDs.remove(move.endpoint.id)
            let failed = error.map { [ServerMoveFailure(endpointName: move.endpoint.connectionAddress, message: $0)] } ?? []
            self.moveNext(remaining.dropFirst(), failures: failures + failed, completion: completion)
        }
    }

    public func setEndpointKeepalive(
        _ endpoint: EndpointRecord,
        enabled: Bool,
        targets: KeepaliveTargets,
        completion: @escaping @MainActor @Sendable (Bool, String?) -> Void
    ) {
        guard supportsEndpointKeepalive else {
            let message = endpointCompatibilityMessage("切换空闲占卡", capability: "endpoint_keepalive")
            errorMessage = message
            completion(false, message)
            return
        }
        var keepalivePayload: [String: Any] = ["enabled": enabled]
        keepalivePayload.merge(targets.payload) { _, target in target }
        keepalivePayload["expected_version"] = endpoint.version
        let changed = KeepaliveTarget.allCases.filter { targets[$0] != endpoint.keepalive.targets[$0] }
        performEndpointMutation(
            endpoint,
            path: "api/v2/endpoints/\(endpoint.id)/keepalive",
            method: "POST",
            payload: keepalivePayload,
            successMessage: changed.isEmpty
                ? (enabled
                    ? (endpoint.keepalive.isEnabled && endpoint.keepalive.cooldownRemainingSeconds > 0
                        ? "已立即启动 \(endpoint.displayName) 的空闲占卡。"
                        : "已开启 \(endpoint.displayName) 的空闲自动占卡策略。")
                    : "已关闭 \(endpoint.displayName) 的空闲自动占卡策略。")
                : (enabled && endpoint.keepalive.isActive
                    ? "已把 \(endpoint.displayName) 的占卡目标改为\(targets.describe(changed))，正在占卡的卡已按新目标重新占上。"
                    : "已把 \(endpoint.displayName) 的占卡目标改为\(targets.describe(changed))，下次占卡时生效。"),
            completion: completion
        )
    }

    public func saveServerGroup(
        _ draft: ServerGroupDraft,
        editing group: ServerGroupRecord?,
        completion: @escaping @MainActor @Sendable (ServerGroupRecord?, String?) -> Void
    ) {
        let action = group == nil ? "创建服务器分组" : "更新服务器分组"
        guard supportsServerGroupCRUD else {
            let message = endpointCompatibilityMessage(action, capability: "server_group_crud")
            errorMessage = message
            completion(nil, message)
            return
        }
        var payload: [String: Any] = [
            "display_name": draft.displayName,
            "workspace_path": draft.workspacePath,
            "description": draft.description,
        ]
        if let group {
            guard let version = group.version else {
                completion(nil, "请先刷新分组，再重新打开编辑。")
                return
            }
            payload["expected_version"] = version
        }
        performMutationWithPayload(
            path: "api/v2/server-groups" + (group.map { "/\($0.id)" } ?? ""),
            method: group == nil ? "POST" : "PATCH",
            payload: payload
        ) { [weak self] result, error in
            guard let self else { return }
            defer { self.reload() }
            if let error {
                completion(nil, error)
                return
            }
            guard let raw = result?["server_group"] as? [String: Any],
                  let saved = ServerGroupRecord(raw: raw),
                  saved.version != nil, group == nil || saved.id == group?.id else {
                completion(nil, "尚未确认分组的保存结果。请刷新后再调整成员。")
                return
            }
            self.notice = group == nil ? "已创建分组 \(saved.displayName)。" : "已更新分组 \(saved.displayName)。"
            self.errorMessage = nil
            completion(saved, nil)
        }
    }

    public func deleteServerGroup(
        _ group: ServerGroupRecord,
        completion: @escaping @MainActor @Sendable (Bool, String?) -> Void
    ) {
        guard supportsServerGroupCRUD else {
            let message = endpointCompatibilityMessage("删除服务器分组", capability: "server_group_crud")
            errorMessage = message
            completion(false, message)
            return
        }
        performMutationWithPayload(
            path: "api/v2/server-groups/\(group.id)",
            method: "DELETE",
            expectedVersion: group.version,
            payload: [:]
        ) { [weak self] _, error in
            guard let self else { return }
            if let error {
                completion(false, error)
                return
            }
            self.notice = "已删除分组 \(group.displayName)。"
            self.errorMessage = nil
            self.reload()
            completion(true, nil)
        }
    }

    static func endpointCreatePayload(_ draft: EndpointDraft) -> [String: Any] {
        var payload: [String: Any] = [
            "host": draft.host,
            "port": draft.port,
            "ssh_user": draft.sshUser,
            "observation_profile": draft.observationProfile,
            "labels": ["desktop-app"],
        ]
        if let serverGroupID = draft.serverGroupID {
            payload["server_group_id"] = serverGroupID
            payload["workspace_path_override"] = draft.workspacePathOverride ?? NSNull()
        } else {
            payload["workspace_path"] = draft.workspacePath
        }
        // The occupancy helper is attached by the broker when a person turns
        // occupancy on, which is the moment that authorizes it. Guessing it
        // here from the observation profile was a second path to the same
        // decision, and it guessed from a profile that no longer exists.
        return payload
    }

    static func endpointUpdatePayload(_ draft: EndpointUpdateDraft, version: String?, groupVersion: String?) -> [String: Any] {
        var payload: [String: Any] = [
            "ssh_user": draft.sshUser,
            "observation_profile": draft.observationProfile,
        ]
        payload["expected_version"] = version
        payload["group_version"] = groupVersion
        if let serverGroupID = draft.serverGroupID {
            payload["server_group_id"] = serverGroupID
            payload["workspace_path_override"] = draft.workspacePathOverride ?? NSNull()
        } else {
            payload["workspace_path"] = draft.workspacePath
            if draft.includesGroupAssignment {
                payload["server_group_id"] = NSNull()
            }
        }
        return payload
    }

    private func performEndpointMutation(
        _ endpoint: EndpointRecord,
        path: String,
        method: String,
        payload: [String: Any],
        successMessage: String,
        completion: @escaping @MainActor @Sendable (Bool, String?) -> Void
    ) {
        guard allowsEndpointLifecycleMutations else {
            let message = endpointLifecycleMutationUnavailableReason
            errorMessage = message
            completion(false, message)
            return
        }
        guard !mutatingEndpointIDs.contains(endpoint.id) else {
            let message = "这台服务器的设置正在更新，请稍候。"
            errorMessage = message
            completion(false, message)
            return
        }
        mutatingEndpointIDs.insert(endpoint.id)
        performMutationWithPayload(path: path, method: method, payload: payload) { [weak self] _, error in
            guard let self else { return }
            self.mutatingEndpointIDs.remove(endpoint.id)
            if let error {
                completion(false, error)
                return
            }
            self.notice = successMessage
            self.errorMessage = nil
            self.reload()
            completion(true, nil)
        }
    }

    static func apiErrorCode(from data: Data?) -> String? {
        guard
            let data,
            let payload = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
            let error = payload["error"] as? [String: Any]
        else {
            return nil
        }
        return error["code"] as? String
    }

    public func releaseLease(_ lease: LeaseRecord, confirmedProcesses: [GPUProcessRecord], completion: @escaping @MainActor @Sendable (Bool, String?) -> Void) {
        guard supportsOperatorLeaseRelease else {
            let message = "当前本机服务版本不支持人工归还其他 Agent 的租约，请先升级并重启 ServerPilot。"
            errorMessage = message
            completion(false, message)
            return
        }
        guard allowsMutations else {
            let message = mutationUnavailableMessage
            errorMessage = message
            completion(false, message)
            return
        }
        guard let url = baseURL?
            .appendingPathComponent("api/v2/operator/leases")
            .appendingPathComponent(lease.id)
            .appendingPathComponent("release")
        else {
            let message = "本机服务尚未连接。"
            errorMessage = message
            completion(false, message)
            return
        }
        guard let epoch = lease.resourceEpoch else {
            let message = "尚未确认任务所用的卡，请刷新后再归还。"
            errorMessage = message
            completion(false, message)
            return
        }
        let requestBody: [String: Any] = [
            "reason": "desktop release",
            "expected_epoch": epoch,
            "expected_process_keys": Set(confirmedProcesses.map(\.id)).sorted(),
        ]
        guard let body = try? JSONSerialization.data(withJSONObject: requestBody) else {
            let message = "无法编码归还请求。"
            errorMessage = message
            completion(false, message)
            return
        }
        // A timeout and an App restart must identify the same return.
        guard !lease.returnPending, !releasingLeaseIDs.contains(lease.id) else {
            completion(false, "这个任务正在归还，请稍候。")
            return
        }
        releasingLeaseIDs.insert(lease.id)
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.httpBody = body
        // Returning ends the task's processes first: a check on the server,
        // SIGTERM, a ten-second grace, SIGKILL for what is left, then a fresh
        // collection so the cards show free.
        request.timeoutInterval = 90
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.setValue(actorID, forHTTPHeaderField: "X-ServerPilot-Actor")
        request.setValue("desktop-app", forHTTPHeaderField: "X-ServerPilot-Client")
        request.setValue("return-\(lease.id)-\(epoch)", forHTTPHeaderField: "Idempotency-Key")
        mutationSession.dataTask(with: request) { [weak self] data, response, error in
            Task { @MainActor in
                guard let self else { return }
                self.releasingLeaseIDs.remove(lease.id)
                if let error {
                    let message = "归还失败：\(error.localizedDescription)"
                    self.errorMessage = message
                    completion(false, message)
                    return
                }
                guard let response = response as? HTTPURLResponse else {
                    let message = "归还失败：未收到有效响应。"
                    self.errorMessage = message
                    completion(false, message)
                    return
                }
                guard (200..<300).contains(response.statusCode) else {
                    let message = "归还失败：\(self.apiErrorMessage(from: data) ?? "服务拒绝了此操作。")"
                    self.errorMessage = message
                    completion(false, message)
                    return
                }
                self.raiseMinimumRequiredSnapshotRevision(from: data)
                let stopped = (self.apiPayload(from: data)?["stopped_processes"] as? [[String: Any]]) ?? []
                self.notice = "已归还任务。" + (Self.processStopSummary(stopped).map { " \($0)" } ?? "")
                self.errorMessage = nil
                self.reload()
                completion(true, nil)
            }
        }.resume()
    }

    /// Preserve what the person confirmed even if a refresh arrived while
    /// the alert was open. The server rechecks the job and its attempt.
    func controlJob(
        _ job: JobRecord, action: JobRecord.Control,
        completion: @escaping @MainActor @Sendable (Bool, String?) -> Void
    ) {
        guard job.control == action, let version = job.version else {
            let message = "当前无法\(action.label)，请刷新后核对状态。"
            feedback = Feedback(.refused, message)
            completion(false, message)
            return
        }
        guard cancellingJobIDs.insert(job.id).inserted else {
            completion(false, "这个作业已有请求正在处理。")
            return
        }
        performMutationWithPayload(
            path: "api/v2/jobs/cancel",
            payload: [
                "project": job.projectID, "task": job.task, "job_id": job.id, "attempt": job.attempt,
                "version": version, "action": action.rawValue,
            ],
            desktopClient: true
        ) { [weak self] payload, error in
            guard let self else { return }
            self.cancellingJobIDs.remove(job.id)
            defer { self.reload() }
            if let error {
                completion(false, error)
                return
            }
            guard let result = payload?["job"] as? [String: Any], result.string("job_id") == job.id,
                  result.optionalInt("attempt") == job.attempt,
                  let state = result.string("state"), ["cancelled", "stopping"].contains(state),
                  state != "stopping" || result.string("pending_action") == action.rawValue else {
                let message = "尚未确认\(action.label)结果，请查看最新作业状态。"
                self.feedback = Feedback(.pending, message)
                completion(false, message)
                return
            }
            self.errorMessage = nil
            if state == "cancelled" {
                self.notice = action == .cancelWaiting ? "已取消排队「\(job.task)」。" : "已停止作业「\(job.task)」。"
            } else {
                self.showPendingJob(job, message: "已请求\(action.label)「\(job.task)」，等待服务器确认。")
            }
            completion(true, nil)
        }
    }

    private func showPendingJob(_ job: JobRecord, message: String) {
        let item = Feedback(.pending, message)
        feedback = item
        pendingJobFeedback = (item.id, job.id)
    }

    private func reconcilePendingJobs(_ snapshot: BrokerSnapshot) {
        guard let pending = pendingJobFeedback else { return }
        guard feedback?.id == pending.feedbackID else {
            pendingJobFeedback = nil
            return
        }
        let current = snapshot.jobsByState.activeByID[pending.jobID]
        guard current?.pendingAction == nil else { return }
        pendingJobFeedback = nil
        if current?.controlChanged == true {
            feedback = Feedback(.refused, "作业状态已变，操作未生效。请核对后再决定。")
        } else {
            // Absence from the active list alone does not prove cancellation.
            // Show the actual outcome in the job results.
            feedback = nil
        }
    }

    /// What returning a task did to its processes, in one line: how many
    /// ended, and each one that did not, with why.
    static func processStopSummary(_ outcomes: [[String: Any]]) -> String? {
        guard !outcomes.isEmpty else { return nil }
        let ended = outcomes.filter { ["stopped", "killed", "already_gone"].contains($0.string("result") ?? "") }
        let left = outcomes.filter { !["stopped", "killed", "already_gone"].contains($0.string("result") ?? "") }
        var line = "结束了 \(ended.count) 个进程。"
        if !left.isEmpty {
            let reasons = left.map { item in
                "PID \(item.int("pid")) \(item.string("executable") ?? "")：\(item.string("detail") ?? "未能结束")"
            }
            line += " \(left.count) 个没有结束（\(reasons.joined(separator: "；"))），它们仍占着卡。"
        }
        return line
    }

    private func configureSnapshotClient(
        _ snapshotClient: BrokerSnapshotClient,
        endpointTelemetryHistoryClient: BrokerEndpointTelemetryHistoryClient?,
        serviceInfo: ServiceInfo,
        startPeriodicRefresh: Bool
    ) {
        invalidateRefreshWork()
        invalidateEndpointTelemetryHistoryWork()
        self.snapshotClient = snapshotClient
        self.endpointTelemetryHistoryClient = endpointTelemetryHistoryClient
        self.serviceInfo = serviceInfo
        if startPeriodicRefresh {
            startPeriodicRefreshLoop()
            startPulseLoop()
        }
        requestRefresh()
        requestObservationProfiles()
    }

    public func requestObservationProfiles() {
        guard let url = baseURL?.appendingPathComponent("api/v2/observation-profiles") else {
            return
        }
        var request = URLRequest(url: url)
        request.timeoutInterval = 6
        request.setValue(actorID, forHTTPHeaderField: "X-ServerPilot-Actor")
        mutationSession.dataTask(with: request) { [weak self] data, _, _ in
            Task { @MainActor in
                guard let self else { return }
                guard
                    let data,
                    let object = try? JSONSerialization.jsonObject(with: data),
                    let envelope = object as? [String: Any],
                    let rows = envelope["data"] as? [[String: Any]]
                else {
                    return
                }
                let profiles = rows.compactMap(ObservationProfileRecord.init(raw:))
                if !profiles.isEmpty {
                    self.observationProfiles = profiles
                }
            }
        }.resume()
    }

    private func completeEndpointTelemetryHistory(
        _ result: Result<EndpointTelemetryHistory, Error>,
        for key: EndpointTelemetryHistoryCacheKey,
        generation: UInt64
    ) {
        guard endpointTelemetryHistoryGenerations[key] == generation else { return }
        endpointTelemetryHistoryTasks[key] = nil
        let isActiveRequest = activeEndpointTelemetryHistoryKey == key
        if isActiveRequest {
            activeEndpointTelemetryHistoryKey = nil
            endpointTelemetryHistoryLoading.remove(key.endpointID)
        }
        switch result {
        case .success(let history):
            guard history.endpointID == key.endpointID, history.range == key.range else {
                setEndpointTelemetryHistoryError(BrokerRefreshError.invalidSnapshot, for: key.endpointID)
                return
            }
            cacheEndpointTelemetryHistory(history, for: key)
            if isActiveRequest {
                presentEndpointTelemetryHistory(history, for: key)
            }
        case .failure(let error):
            if isActiveRequest {
                setEndpointTelemetryHistoryError(error, for: key.endpointID)
            }
        }
    }

    private func cancelInactiveEndpointTelemetryHistoryRequests(keeping key: EndpointTelemetryHistoryCacheKey) {
        let inactiveRequests = endpointTelemetryHistoryTasks.filter { $0.key != key }
        for (inactiveKey, task) in inactiveRequests {
            task.cancel()
            endpointTelemetryHistoryTasks[inactiveKey] = nil
            endpointTelemetryHistoryGenerations[inactiveKey] = (endpointTelemetryHistoryGenerations[inactiveKey] ?? 0) &+ 1
            endpointTelemetryHistoryLoading.remove(inactiveKey.endpointID)
        }
        if activeEndpointTelemetryHistoryKey != key {
            activeEndpointTelemetryHistoryKey = nil
        }
    }

    private func cachedEndpointTelemetryHistory(
        for key: EndpointTelemetryHistoryCacheKey
    ) -> EndpointTelemetryHistory? {
        guard let cached = endpointTelemetryHistoryCache[key] else { return nil }
        let age = max(0, dateProvider().timeIntervalSince(cached.fetchedAt))
        guard age <= Self.endpointTelemetryHistoryCacheMaximumAge else {
            endpointTelemetryHistoryCache[key] = nil
            endpointTelemetryHistoryCacheRecency.removeAll { $0 == key }
            return nil
        }
        endpointTelemetryHistoryCacheRecency.removeAll { $0 == key }
        endpointTelemetryHistoryCacheRecency.append(key)
        return cached.history
    }

    private func cacheEndpointTelemetryHistory(
        _ history: EndpointTelemetryHistory,
        for key: EndpointTelemetryHistoryCacheKey
    ) {
        endpointTelemetryHistoryCache[key] = CachedEndpointTelemetryHistory(
            history: history,
            fetchedAt: dateProvider()
        )
        endpointTelemetryHistoryCacheRecency.removeAll { $0 == key }
        endpointTelemetryHistoryCacheRecency.append(key)
        while endpointTelemetryHistoryCacheRecency.count > Self.endpointTelemetryHistoryCacheLimit {
            let leastRecentKey = endpointTelemetryHistoryCacheRecency.removeFirst()
            endpointTelemetryHistoryCache[leastRecentKey] = nil
        }
    }

    private func presentEndpointTelemetryHistory(
        _ history: EndpointTelemetryHistory,
        for key: EndpointTelemetryHistoryCacheKey
    ) {
        if endpointTelemetryHistory[key.endpointID] != history {
            endpointTelemetryHistory[key.endpointID] = history
        }
        if endpointTelemetryHistoryLoading.contains(key.endpointID) {
            endpointTelemetryHistoryLoading.remove(key.endpointID)
        }
        if endpointTelemetryHistoryErrors[key.endpointID] != nil {
            endpointTelemetryHistoryErrors[key.endpointID] = nil
        }
    }

    private func setEndpointTelemetryHistoryError(_ error: Error, for endpointID: String) {
        endpointTelemetryHistoryLoading.remove(endpointID)
        let message = "无法读取资源历史：\(error.localizedDescription)"
        if endpointTelemetryHistoryErrors[endpointID] != message {
            endpointTelemetryHistoryErrors[endpointID] = message
        }
    }

    private func requestRefresh() {
        guard snapshotClient != nil else { return }
        if activeRefreshTask != nil {
            pendingRefresh = true
            return
        }
        startRefresh()
    }

    /// Every probe of every server moves the revision, so a new one is not by itself
    /// a reason to fetch the whole state again.  A person's own actions do not come
    /// through here: they refresh at once.
    @discardableResult
    func requestRefreshIfDue() -> Bool {
        let spacing = windowVisible ? refreshIntervalSeconds : Self.refreshSpacingHiddenSeconds
        if let last = lastRefreshStartedAt, dateProvider().timeIntervalSince(last) < spacing {
            return false
        }
        requestRefresh()
        return true
    }

    private func startRefresh() {
        guard let snapshotClient else { return }
        lastRefreshStartedAt = dateProvider()
        refreshGeneration &+= 1
        let generation = refreshGeneration
        let actorID = self.actorID
        let timeoutSeconds = refreshTimeoutSeconds
        isRefreshing = true
        activeRefreshTask = Task { [weak self] in
            let result = await Self.fetchSnapshot(
                snapshotClient,
                actorID: actorID,
                timeoutSeconds: timeoutSeconds
            )
            self?.completeRefresh(result, generation: generation)
        }
    }

    private static func fetchSnapshot(
        _ client: BrokerSnapshotClient,
        actorID: String,
        timeoutSeconds: TimeInterval
    ) async -> Result<BrokerSnapshot, Error> {
        let requestTask = Task {
            try await client.snapshot(actorID: actorID)
        }
        let timeoutTask = Task<BrokerSnapshot, Error> {
            try await Task.sleep(nanoseconds: secondsToNanoseconds(timeoutSeconds))
            throw BrokerRefreshError.timeout
        }
        return await withTaskCancellationHandler {
            await withCheckedContinuation { continuation in
                let lock = NSLock()
                var didResume = false
                func resume(_ result: Result<BrokerSnapshot, Error>) {
                    lock.lock()
                    defer { lock.unlock() }
                    guard !didResume else { return }
                    didResume = true
                    requestTask.cancel()
                    timeoutTask.cancel()
                    continuation.resume(returning: result)
                }
                Task {
                    do {
                        resume(.success(try await requestTask.value))
                    } catch {
                        resume(.failure(error))
                    }
                }
                Task {
                    do {
                        resume(.success(try await timeoutTask.value))
                    } catch {
                        resume(.failure(error))
                    }
                }
            }
        } onCancel: {
            requestTask.cancel()
            timeoutTask.cancel()
        }
    }

    private func completeRefresh(_ result: Result<BrokerSnapshot, Error>, generation: UInt64) {
        guard generation == refreshGeneration else { return }
        activeRefreshTask = nil
        let shouldDiscard = discardedRefreshGeneration == generation
        if shouldDiscard {
            discardedRefreshGeneration = nil
        } else {
            switch result {
            case .success(let snapshot):
                if let revisionError = snapshotRevisionFloorError(for: snapshot) {
                    if isConnected {
                        self.isConnected = false
                    }
                    let failedFreshness: BrokerRefreshFreshness = lastGoodSnapshot == nil ? .failed : .stale
                    if freshness != failedFreshness {
                        self.freshness = failedFreshness
                    }
                    let message = "无法更新资源：\(revisionError.localizedDescription)"
                    refreshOwnsError = true
                    if errorMessage != message {
                        self.errorMessage = message
                    }
                } else {
                    reconcilePendingJobs(snapshot)
                    let shouldPublishSnapshot = !self.snapshot.isSemanticallyEquivalentForRefresh(to: snapshot)
                    if shouldPublishSnapshot {
                        self.snapshot = snapshot
                    }
                    if shouldPublishSnapshot || lastGoodSnapshot == nil {
                        self.lastGoodSnapshot = snapshot
                    }
                    // A successful state response means the local control
                    // plane is current. Individual endpoints can still be
                    // offline or have old telemetry; those states are already
                    // carried by EndpointRecord/GPURecord and must not make
                    // the entire desktop snapshot appear expired.
                    if freshness != .fresh {
                        self.freshness = .fresh
                    }
                    if !isConnected {
                        self.isConnected = true
                    }
                    self.lastUpdated = dateProvider()
                    consecutiveRefreshFailures = 0
                    if refreshOwnsError {
                        self.errorMessage = nil
                        refreshOwnsError = false
                    }
                    if let requiredRevision = minimumRequiredSnapshotRevision,
                       let snapshotRevision = snapshot.snapshotRevision,
                       snapshotRevision >= requiredRevision {
                        minimumRequiredSnapshotRevision = nil
                    }
                }
            case .failure(let error):
                consecutiveRefreshFailures += 1
                // One slow answer is not an outage. Everything a person can do
                // stops once this flips, so it takes two in a row.
                if lastGoodSnapshot != nil, consecutiveRefreshFailures < Self.failuresBeforeStale {
                    break
                }
                if isConnected {
                    self.isConnected = false
                }
                let failedFreshness: BrokerRefreshFreshness = lastGoodSnapshot == nil ? .failed : .stale
                if freshness != failedFreshness {
                    self.freshness = failedFreshness
                }
                let message = "无法更新资源：\(error.localizedDescription)"
                refreshOwnsError = true
                if errorMessage != message {
                    self.errorMessage = message
                }
            }
        }
        if pendingRefresh {
            pendingRefresh = false
            startRefresh()
        } else {
            isRefreshing = false
        }
    }

    // ---- pulse ----

    private func startPulseLoop() {
        pulseTask?.cancel()
        guard refreshIntervalSeconds > 0 else { return }
        pulseTask = Task { [weak self] in
            while !Task.isCancelled {
                await self?.checkPulse()
                let interval = (self?.windowVisible ?? true)
                    ? Self.pulseIntervalVisibleSeconds : Self.pulseIntervalHiddenSeconds
                do {
                    try await Task.sleep(nanoseconds: Self.secondsToNanoseconds(interval))
                } catch {
                    break
                }
            }
        }
    }

    public func checkPulse() async {
        guard let payload = await requestJSON(path: "api/v2/pulse"),
              let pulse = PulseRecord(payload) else { return }
        let previous = lastPulse
        lastPulse = pulse
        guard pulse != previous, previous?.revision != pulse.revision else { return }
        _ = requestRefreshIfDue()
    }

    /// Owned by the task page. A slow history query cannot delay a pulse.
    func followTaskTrends() async {
        guard baseURL != nil else { return }
        while !Task.isCancelled {
            let envelope = await requestJSON(path: "api/v2/utilization-trends")
            guard !Task.isCancelled else { return }
            let data = envelope?["data"] as? [String: Any]
            let trends = data.flatMap(UtilizationTrends.init(payload:)) ?? .empty
            if utilizationTrends != trends { utilizationTrends = trends }
            do { try await Task.sleep(for: .seconds(60)) } catch { return }
        }
    }

    func projectDelegations() async -> [ProjectDelegation]? {
        guard let reply = await requestJSON(path: "api/v2/projects"),
              let rows = reply["projects"] as? [[String: Any]] else { return nil }
        let result = rows.compactMap(ProjectDelegation.init)
        return result.count == rows.count ? result : nil
    }

    func revokeProject(
        _ project: ProjectDelegation,
        completion: @escaping @MainActor @Sendable (ProjectDelegation?, String?) -> Void
    ) {
        guard let payload = project.revocation else {
            completion(nil, "这项委托已失效。")
            return
        }
        // The project list owns errors and retries. A conflict here must never
        // leave a second, stale error banner above unrelated tasks.
        performMutationWithPayload(path: "api/v2/projects", payload: payload, inlineErrors: true) { [weak self] result, error in
            if let error {
                completion(nil, error)
                return
            }
            guard let result, let saved = ProjectDelegation(raw: result), saved.id == project.id,
                  saved.status == .cleared, saved.revision > project.revision else {
                completion(nil, "尚未确认撤销结果，请重新读取。")
                return
            }
            completion(saved, nil)
            self?.reload()
        }
    }

    func jobHistory(_ query: JobHistory.Query) async -> JobHistory.Page? {
        guard let payload = await requestJSON(path: "api/v2/jobs/history", items: query.items) else { return nil }
        return JobHistory.Page(payload: payload)
    }

    private func requestJSON(path: String, items: [URLQueryItem] = []) async -> [String: Any]? {
        guard var url = baseURL?.appendingPathComponent(path) else { return nil }
        if !items.isEmpty {
            var components = URLComponents(url: url, resolvingAgainstBaseURL: false)
            components?.queryItems = items
            // The server decodes form-style queries, where a literal '+' means a space.
            let query = components?.percentEncodedQuery?.replacingOccurrences(of: "+", with: "%2B")
            components?.percentEncodedQuery = query
            guard let endpoint = components?.url else { return nil }
            url = endpoint
        }
        var request = URLRequest(url: url)
        request.timeoutInterval = refreshTimeoutSeconds
        request.setValue(actorID, forHTTPHeaderField: "X-ServerPilot-Actor")
        guard let (data, response) = try? await mutationSession.data(for: request),
              (response as? HTTPURLResponse)?.statusCode == 200 else { return nil }
        return try? JSONSerialization.jsonObject(with: data) as? [String: Any]
    }

    private func startPeriodicRefreshLoop() {
        periodicRefreshTask?.cancel()
        guard refreshIntervalSeconds > 0 else { return }
        let intervalSeconds = refreshIntervalSeconds
        periodicRefreshTask = Task { [weak self] in
            while !Task.isCancelled {
                do {
                    try await Task.sleep(nanoseconds: Self.secondsToNanoseconds(intervalSeconds))
                } catch {
                    break
                }
                self?.requestRefreshIfDue()
            }
        }
    }

    private func invalidateRefreshWork() {
        periodicRefreshTask?.cancel()
        periodicRefreshTask = nil
        pulseTask?.cancel()
        pulseTask = nil
        invalidateActiveRefresh()
    }

    private func invalidateEndpointTelemetryHistoryWork() {
        endpointTelemetryHistoryTasks.values.forEach { $0.cancel() }
        endpointTelemetryHistoryTasks.removeAll()
        endpointTelemetryHistoryGenerations.removeAll()
        endpointTelemetryHistoryCache.removeAll()
        endpointTelemetryHistoryCacheRecency.removeAll()
        activeEndpointTelemetryHistoryKey = nil
        endpointTelemetryHistoryLoading.removeAll()
        endpointTelemetryHistoryErrors.removeAll()
        endpointTelemetryHistory.removeAll()
    }

    private func invalidateActiveRefresh() {
        refreshGeneration &+= 1
        pendingRefresh = false
        discardedRefreshGeneration = nil
        activeRefreshTask?.cancel()
        activeRefreshTask = nil
        isRefreshing = false
    }

    /// What the control plane may spend before answering, for the paths that
    /// wait on a server; everything else is a local database write. Giving
    /// every mutation ten seconds made the app report "提交失败" for a
    /// keepalive switch or a cleanup the server went on to finish.
    private static let slowMutationTimeouts: [(path: String, suffix: Bool, seconds: TimeInterval)] = [
        // Registering observes the new host once.
        ("api/v2/endpoints", false, 90),
        ("/verify", true, 90),
        ("/trust", true, 90),
        // Starting or stopping keepers, then observing.
        ("/keepalive", true, 200),
        // A provider's connect or disconnect.
        ("/connection", true, 70),
        // One fresh collection of the host before the proof.
        ("/release-empty", true, 60),
        ("api/v2/jobs/cancel", false, 30),
    ]

    static func mutationTimeout(forPath path: String) -> TimeInterval {
        slowMutationTimeouts.first { $0.suffix ? path.hasSuffix($0.path) : path == $0.path }?.seconds ?? 10
    }

    private func performMutationWithPayload(
        path: String,
        method: String = "POST",
        expectedVersion: String? = nil,
        payload: [String: Any],
        desktopClient: Bool = false,
        inlineErrors: Bool = false,
        completion: @escaping @MainActor @Sendable ([String: Any]?, String?) -> Void
    ) {
        guard allowsMutations else {
            let message = mutationUnavailableMessage
            if !inlineErrors { errorMessage = message }
            completion(nil, message)
            return
        }
        guard var url = baseURL?.appendingPathComponent(path) else {
            let message = "本机服务尚未连接。"
            if !inlineErrors { errorMessage = message }
            completion(nil, message)
            return
        }
        if let expectedVersion {
            url = url.appending(queryItems: [URLQueryItem(name: "expected_version", value: expectedVersion)])
        }
        guard let body = try? JSONSerialization.data(withJSONObject: payload) else {
            let message = "无法编码提交内容。"
            if !inlineErrors { errorMessage = message }
            completion(nil, message)
            return
        }
        var request = URLRequest(url: url)
        request.httpMethod = method
        request.httpBody = body
        request.timeoutInterval = Self.mutationTimeout(forPath: path)
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.setValue(actorID, forHTTPHeaderField: "X-ServerPilot-Actor")
        request.setValue(UUID().uuidString, forHTTPHeaderField: "Idempotency-Key")
        if desktopClient {
            request.setValue("desktop-app", forHTTPHeaderField: "X-ServerPilot-Client")
        }

        mutationSession.dataTask(with: request) { [weak self] data, response, error in
            Task { @MainActor in
                guard let self else { return }
                if let error {
                    let message = "提交失败：\(error.localizedDescription)"
                    if !inlineErrors { self.errorMessage = message }
                    completion(nil, message)
                    return
                }
                guard let response = response as? HTTPURLResponse else {
                    let message = "提交失败：未收到有效响应。"
                    if !inlineErrors { self.errorMessage = message }
                    completion(nil, message)
                    return
                }
                guard (200..<300).contains(response.statusCode) else {
                    if [404, 405, 501].contains(response.statusCode), Self.apiErrorCode(from: data) == nil {
                        let message = "当前本机服务尚不支持此操作。请升级 ServerPilot 服务后再试。"
                        if !inlineErrors { self.errorMessage = message }
                        completion(nil, message)
                        return
                    }
                    let reason = self.apiErrorMessage(from: data) ?? "服务拒绝了此操作。"
                    let message = inlineErrors ? reason : "提交失败：\(reason)"
                    if !inlineErrors { self.errorMessage = message }
                    completion(nil, message)
                    return
                }
                let payload = self.apiPayload(from: data)
                self.raiseMinimumRequiredSnapshotRevision(from: data)
                completion(payload, nil)
            }
        }.resume()
    }

    private func endpointCompatibilityMessage(_ action: String, capability: String) -> String {
        if serviceInfo?.capabilities.isEmpty == true {
            return "当前本机服务尚未声明 \(capability) 能力；将尝试 \(action)，若失败请升级 ServerPilot 服务。"
        }
        return "当前本机服务不支持\(action)。请升级 ServerPilot 服务后再试。"
    }

    func raiseMinimumRequiredSnapshotRevision(from data: Data?) {
        guard let revision = Self.snapshotRevision(from: data) else { return }
        if let minimumRequiredSnapshotRevision {
            self.minimumRequiredSnapshotRevision = max(minimumRequiredSnapshotRevision, revision)
        } else {
            minimumRequiredSnapshotRevision = revision
        }
        if activeRefreshTask != nil {
            discardedRefreshGeneration = refreshGeneration
            pendingRefresh = true
        }
    }

    private func snapshotRevisionFloorError(for snapshot: BrokerSnapshot) -> BrokerRefreshError? {
        let required = max(
            minimumRequiredSnapshotRevision ?? 0,
            lastGoodSnapshot?.snapshotRevision ?? 0
        )
        guard let received = snapshot.snapshotRevision, received >= required else {
            return .snapshotRevisionBehind(required: required, received: snapshot.snapshotRevision)
        }
        return nil
    }

    private func apiPayload(from data: Data?) -> [String: Any]? {
        guard
            let data,
            let object = try? JSONSerialization.jsonObject(with: data),
            let payload = object as? [String: Any]
        else {
            return nil
        }
        return payload["data"] as? [String: Any] ?? payload
    }

    static func snapshotRevision(from data: Data?) -> Int? {
        guard
            let data,
            let object = try? JSONSerialization.jsonObject(with: data),
            let payload = object as? [String: Any]
        else {
            return nil
        }
        return payload.optionalInt("snapshot_revision")
    }

    private func apiErrorMessage(from data: Data?) -> String? {
        guard
            let data,
            let object = try? JSONSerialization.jsonObject(with: data),
            let payload = object as? [String: Any]
        else {
            return nil
        }
        if let detail = payload["detail"] as? String { return detail }
        if let message = payload["message"] as? String { return message }
        if let error = payload["error"] as? String { return error }
        if let error = payload["error"] as? [String: Any] {
            if let message = error["message"] as? String {
                if let code = error["code"] as? String, !code.isEmpty {
                    return localizedAPIError(code: code, fallback: message)
                }
                return message
            }
            if let code = error["code"] as? String { return localizedAPIError(code: code, fallback: code) }
        }
        if let details = payload["details"] as? [[String: Any]], let first = details.first {
            return first.string("msg") ?? first.string("message")
        }
        return nil
    }

    private func localizedAPIError(code: String, fallback: String) -> String {
        switch code {
        case "endpoint_not_found":
            return "这台服务器已经不在本机资源池中。"
        case "endpoint_has_active_jobs":
            return "这台服务器有未结束的托管作业，请先核对任务页。"
        case "endpoint_has_active_leases":
            return "这台服务器上还有进行中的任务，请先在“任务”页归还后再删除。"
        case "endpoint_keepalive_active":
            return "这台服务器正在占卡，请先结束占卡后再删除。"
        case "endpoint_has_active_allocations":
            return "这台服务器上还有进行中的资源分配，请先结束后再删除。"
        case "server_group_not_found":
            return "找不到这个服务器分组。"
        case "server_group_has_members":
            return "这个分组下还有服务器，请先移出后再删除。"
        case "keepalive_endpoint_connection_in_use":
            return "这台服务器正在占卡，请先结束占卡再移动。"
        case "idempotency_conflict":
            return "该请求标识已用于另一次操作，请核对最新状态后重试。"
        case "job_changed":
            return "作业状态已改变，本次操作未生效。请检查当前进度。"
        case "idempotency_key_required":
            return "本次操作缺少防重复标识，请重试。"
        case "validation_error":
            return "提交内容不完整或格式不正确，请检查后重试。"
        case "no_capacity":
            return "当前无可用容量（no_capacity），本次申请未排队。未获得租约，请勿启动任务。"
        case "keepalive_outcome_uncertain":
            return "占卡程序返回结果不确定，本次没有分配任务。"
        case "keepalive_cuda_target_unavailable":
            return "远端占卡程序已启动，但 PyTorch/CUDA 没有识别出唯一目标 GPU；请检查这台服务器的 CUDA 运行环境。"
        case "keepalive_cuda_runtime_unavailable":
            return "远端 PyTorch 已安装 CUDA 支持，但无法初始化目标 GPU；请检查这台服务器的驱动与 CUDA 运行环境。"
        case "keepalive_cuda_architecture_unsupported":
            return "远端 PyTorch 的 CUDA 内核不支持这台服务器的 GPU 架构。"
        case "keepalive_pytorch_cuda_required":
            return "远端占卡程序使用的 Python 缺少支持 CUDA 的 PyTorch。"
        case "keepalive_cuda_index_mapping_failed":
            return "远端占卡程序无法把目标 GPU UUID 映射到当前 CUDA 设备编号。"
        case "keepalive_cuda_uuid_not_found":
            return "远端当前 PCI GPU 清单中找不到目标 GPU UUID。"
        case "keepalive_adapter_failed":
            return "占卡程序启动或停止失败；下一采集周期会继续尝试。"
        case "keepalive_cleanup_failed":
            return "占卡异常且未能完成清理；请在 APP 中确认该 GPU 的实际状态。"
        case "keepalive_observation_stale", "keepalive_observation_incomplete":
            return "占卡操作后没有取得完整的新状态；下一采集周期会继续尝试。"
        case "keepalive_process_missing":
            return "未检测到占卡程序；该卡仍按可用显示，下一采集周期会继续尝试。"
        case "keepalive_process_still_running":
            return "占卡程序仍在运行，本次没有分配任务。"
        case "keepalive_partial_stop":
            return "部分 GPU 未能确认让位；本次没有分配任务。"
        case "gpu_already_assigned":
            return "选中的 GPU 已分给其他任务。"
        case "held_by_queue":
            return "这些卡属于排队作业：在任务页取消作业即可归还。"
        case "lease_not_found":
            return "找不到这个任务的租约。"
        case "lease_forbidden":
            return "不能操作其他 Agent 的任务。"
        case "lease_return_pending":
            return "任务正在归还，等待服务器确认空闲。不会重复停止进程。"
        case "lease_already_released", "lease_ended":
            return "这个任务已经结束。"
        case "release_reason_required":
            return "归还时需要说明原因。"
        case "plugin_release_failed":
            return "归还结果待确认，分配仍保留。"
        case "operator_client_required", "operator_role_required":
            return "这个操作只能在本机 App 中由人完成。"
        case "lease_endpoint_mismatch":
            return "这个任务在这台服务器上没有占用 GPU。"
        case "conflict_observation_stale":
            return "需要一次完整且最新的服务器采集后才能释放空闲占用。"
        case "conflict_observation_incomplete":
            return "最新采集没有完整覆盖这张 GPU，暂不释放占用。"
        case "empty_workload_lease_required", "lease_has_no_resources":
            return "这个任务已经没有可以清理的 GPU。"
        case "allocation_not_confirmed_idle":
            return "尚未确认整个分配持续空闲。"
        case "lease_recently_live", "lease_holder_recently_alive":
            return "这个任务的持有者最近还在运行或发过心跳；分阶段任务两批之间本来就没有进程，请稍后再试，或让持有者自己归还。"
        case "conflict_process_present":
            return "仍观察到运行中的进程，不能释放这张 GPU 的占用。"
        case "connection_management_unavailable":
            return "这个提供方不管理连接。"
        case "unknown_dependency":
            return "作业不能移到依赖的作业之前，请核对前置任务。"
        case "duplicate_task":
            return "请选择不同的排队作业。"
        case "job_not_found":
            return "找不到这个排队作业，可能已经结束。"
        case "job_forbidden":
            return "这个排队作业属于其他项目。"
        case "server_group_exists", "server_group_name_exists":
            return "组名已被使用，请让 Agent 核对分组。"
        case "server_group_delegated":
            return "该组仍有项目委托。可让 Agent 调整范围，或在设置中撤销委托。"
        case "project_changed":
            return "其他窗口已更改委托，请重新读取后核对。"
        case "state_changed":
            return "其他窗口已更新这条记录，请刷新后重新核对。"
        case "endpoint_address_exists":
            return "这个地址和端口已经登记。请打开已有服务器核对账号和分组。"
        case "host_key_changed", "host_key_expired":
            return "指纹已变更或确认已过期。请重新检查连接并核对指纹。"
        case "host_key_unavailable":
            return "暂时无法获取主机指纹，请检查网络后重试。"
        case "host_key_conflict":
            return "本机保存的主机密钥与这次检查不一致，请重新核对。"
        case "host_key_write_failed":
            return "无法保存主机密钥，请让 Agent 检查本机权限。"
        case "epoch_conflict":
            return "这个任务所用的卡已改变，请刷新后重新确认。"
        case "process_set_changed":
            return "确认后进程发生变化，未发送停止信号。请刷新后重新核对。"
        case "process_stop_unconfirmed":
            return "尚未确认进程已结束，暂时保留这些卡。请检查服务器状态。"
        case "observation_required", "card_in_use":
            return "尚未确认这些卡空闲，请检查进程和采集状态。"
        case "project_active":
            return "项目委托已生效，请按当前范围操作。"
        case "project_expired":
            return "项目委托已过期，如需续期请告知 Agent。"
        case "project_cleared":
            return "项目委托已撤销，请重新核对项目。"
        case "project_scope":
            return "请先在设置中核对项目委托涉及的服务器组。"
        case "invalid_project":
            return "项目名无效，请让 Agent 核对。"
        case "project_quota":
            return "已达到项目并发上限，请等待其他任务归还。"
        case "project_queue_disabled":
            return "该项目未允许托管。"

        case "endpoint_workspace_required":
            return "服务器缺少工作目录。可移入有默认路径的组，或让 Agent 补齐。"
        case "keepalive_helper_incompatible":
            return "远端占卡 helper 版本或能力不匹配；请先完成该服务器的 helper 升级。"
        case "keepalive_helper_unreachable":
            return "暂时连不上这台服务器的占卡 helper，没有改动任何占卡；稍后重试。"
        case "keepalive_attestation_invalid":
            return "远端占卡程序的身份校验未通过；该 GPU 暂不可申请。"
        case "keepalive_observation_failed":
            return "占卡操作后没有取得完整的新状态；下一采集周期会继续尝试。"
        case "invalid_keepalive_protocol":
            return "服务返回了无法识别的占卡状态；请更新 ServerPilot。"
        case "body_too_large":
            return "请求内容过大。"
        case "rate_limited":
            return "操作太频繁，请一分钟后再试。"
        default:
            return fallback.range(of: "[\\u{4e00}-\\u{9fff}]", options: .regularExpression) != nil
                ? fallback
                : "操作未完成（\(code)）。"
        }
    }

    private var mutationUnavailableMessage: String {
        mutationUnavailableReason
    }

    private static func secondsToNanoseconds(_ seconds: TimeInterval) -> UInt64 {
        UInt64(max(0, seconds) * 1_000_000_000)
    }
}
