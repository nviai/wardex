// Claude gateway — /admin/api/gateway. Mirrors wardex/gateway/service.py
// (ClaudeGateway.status) and wardex/api/gateway_routes.py.

import Foundation

struct GatewayConfigDTO: Decodable, Equatable, Sendable {
    let mode: String
    let fallbackChain: [String]
    let localModel: String?
    let localSmallModel: String?
    let smallTasksLocal: Bool
    let proactiveThreshold: Double
    let upstreamUrl: String
    // Optional pay-per-token fallback; optional fields so older servers decode.
    let apiKeyFallback: Bool?
    let apiKey: GatewayApiKeyDTO?
    let apiKeyDailyTokenLimit: Int?
}

/// Never the key itself: whether one is set, where it comes from
/// ("settings" | "env"), and its last four characters.
struct GatewayApiKeyDTO: Decodable, Equatable, Sendable {
    let configured: Bool
    let source: String?
    let last4: String?
}

/// Requests and tokens billed on the API key, counted apart from the plan.
struct ApiKeyDayDTO: Decodable, Equatable, Sendable {
    let requests: Int
    let errors: Int
    let inputTokens: Int
    let outputTokens: Int
    let cacheCreationInputTokens: Int
    let cacheReadInputTokens: Int
}

struct ApiKeyUsageDTO: Decodable, Equatable, Sendable {
    let today: ApiKeyDayDTO
    let cappedTokensToday: Int
    let dailyTokenLimit: Int?
    let remainingToday: Int?
}

struct QuotaBucketDTO: Decodable, Equatable, Sendable {
    let utilization: Double?
    let reset: Double?
    let status: String?
}

struct GatewayQuotaDTO: Decodable, Equatable, Sendable {
    let status: String?
    let updatedAt: Double?
    let buckets: [String: QuotaBucketDTO]
    let accountBlockedUntil: Double?
    let accountBlockReason: String?
}

struct GatewayEventDTO: Decodable, Equatable, Sendable {
    let at: Double
    let kind: String
    let model: String
    let detail: String
}

struct ClaudeLoginDTO: Decodable, Equatable, Sendable {
    let installed: Bool
    let loggedIn: Bool
    let authMethod: String?
}

struct GatewayStatusDTO: Decodable, Sendable {
    let config: GatewayConfigDTO
    let quota: GatewayQuotaDTO
    let counters: [String: Int]
    let lastRoute: GatewayEventDTO?
    let events: [GatewayEventDTO]
    let claudeLogin: ClaudeLoginDTO?
    let apiKeyUsage: ApiKeyUsageDTO?
}

/// PUT body; nil fields are left unchanged on the server.
struct GatewayPatch: Encodable, Sendable {
    var routeMode: String?
    var fallbackChain: [String]?
    var localModel: String?
    var smallTasksLocal: Bool?
    var proactiveThreshold: Double?
    var apiKeyFallback: Bool?
    /// Write-only: a new key, or "" to remove it. The server never returns it.
    var anthropicApiKey: String?
    var apiKeyDailyTokenLimit: Int?
}

// MARK: - Codex gateway — /admin/api/gateway/codex. Mirrors
// wardex/gateway/codex_service.py (CodexGateway.status) and codex_quota.py.

struct CodexGatewayConfigDTO: Decodable, Equatable, Sendable {
    /// Default route for `wardex codex`: "codex" (ChatGPT login) | "local" | "auto".
    let mode: String
    let localModel: String?
    let proactiveThreshold: Double
    let upstreamUrl: String?
}

/// One ChatGPT plan window; `usedPercent` is 0-100 (can exceed 100).
struct CodexWindowDTO: Decodable, Equatable, Sendable {
    let usedPercent: Double?
    let windowMinutes: Double?
    let reset: Double?
    let label: String?
}

struct CodexCreditsDTO: Decodable, Equatable, Sendable {
    let hasCredits: Bool?
    let unlimited: Bool?
    let balance: String?
}

struct CodexQuotaDTO: Decodable, Equatable, Sendable {
    let updatedAt: Double?
    let activeLimit: String?
    let limitName: String?
    let planType: String?
    /// Limit family ("codex", ...) → window ("primary" | "secondary").
    let limits: [String: [String: CodexWindowDTO]]
    let credits: CodexCreditsDTO?
    let blockedUntil: Double?
    let blockReason: String?
}

/// `installed`: `codex` on the server's PATH. `loggedIn`: a saved login file
/// exists; Codex can keep the login in the keychain, so false is a hint only.
struct CodexLoginDTO: Decodable, Equatable, Sendable {
    let installed: Bool
    let loggedIn: Bool
}

struct CodexGatewayStatusDTO: Decodable, Sendable {
    let config: CodexGatewayConfigDTO
    let quota: CodexQuotaDTO
    let counters: [String: Int]
    let lastRoute: GatewayEventDTO?
    let lastFallback: GatewayEventDTO?
    let events: [GatewayEventDTO]
    let codexLogin: CodexLoginDTO?
}

/// PUT body; nil fields are left unchanged on the server. `localModel: ""`
/// clears the model.
struct CodexGatewayPatch: Encodable, Equatable, Sendable {
    var routeMode: String?
    var localModel: String?
    var proactiveThreshold: Double?
}
