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
}

/// PUT body; nil fields are left unchanged on the server.
struct GatewayPatch: Encodable, Sendable {
    var routeMode: String?
    var fallbackChain: [String]?
    var localModel: String?
    var smallTasksLocal: Bool?
    var proactiveThreshold: Double?
}
