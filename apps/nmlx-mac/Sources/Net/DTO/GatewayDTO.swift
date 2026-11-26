// Claude gateway — /admin/api/gateway. Mirrors nmlx/gateway/service.py
// (ClaudeGateway.status) and nmlx/api/gateway_routes.py.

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
