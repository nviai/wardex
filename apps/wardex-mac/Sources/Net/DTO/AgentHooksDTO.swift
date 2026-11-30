// Agent hooks — /admin/api/agent-hooks payloads. Mirrors
// wardex/agent_hooks/config.py (AgentHooksSettings.to_dict) and
// wardex/api/hooks_routes.py (_snapshot, stats). Feature and agent dictionary
// keys stay snake_case: key strategies only rewrite struct property names.

import Foundation

/// One feature's config. `mode` is always present in the main settings; the
/// knobs only exist for the features that use them, so they stay optional and
/// are omitted on encode when nil.
struct AgentHookFeatureConfig: Codable, Equatable, Sendable {
    var mode: String?
    var thresholdTokens: Int?
    var keepHeadLines: Int?
    var keepTailLines: Int?
    var maxReadTokens: Int?
    var pathRuleMinTokens: Int?
    var action: String?
    var minContextTokens: Int?
    var minUsd: Double?
    /// S3 / Q1 (LLM tier): give up on the local model after this long.
    var timeoutMs: Int?
    /// Q1: skip edits smaller than this.
    var minChangedLines: Int?
}

/// Optional local-model tier used by S3 and Q1. An empty model means "only
/// use a model that is already loaded".
struct AgentHookLLMConfig: Codable, Equatable, Sendable {
    var enabled: Bool?
    var model: String?
    var maxTokens: Int?
}

struct AgentHookProject: Codable, Equatable, Sendable, Identifiable {
    var path: String
    /// Per-feature overrides; usually just `mode`.
    var features: [String: AgentHookFeatureConfig]?

    var id: String { path }
}

struct AgentHooksSettingsDTO: Codable, Equatable, Sendable {
    var enabled: Bool
    var failPolicy: String
    var agents: [String: Bool]
    var metricsEnabled: Bool
    var retentionDays: Int
    var features: [String: AgentHookFeatureConfig]
    var projects: [AgentHookProject]
    // Newer servers only; nil (and omitted on encode) against older ones.
    var llm: AgentHookLLMConfig?
    var storeSamples: Bool?
    var holdoutPercent: Int?
    /// Opaque to the app; round-tripped unchanged so a save never drops it.
    var trustedProjectFiles: AnyCodable?
}

struct AgentHookInstallStatus: Decodable, Equatable, Sendable {
    let agent: String
    let path: String
    let installed: Bool
    let complete: Bool?
    let events: [String]?
    let needsTrust: Bool?
    let error: String?
}

struct AgentHooksSnapshotDTO: Decodable, Sendable {
    let settings: AgentHooksSettingsDTO
    let agents: [String: AgentHookInstallStatus]
    let settingsPath: String?
    /// Project rule files S3 reads, with their trust state. Newer servers only.
    let projectFiles: [AgentHookProjectFile]?
    /// Feature → recommended mode (what "Reset to recommended" sets).
    /// Newer servers only.
    let recommendedModes: [String: String]?

    private enum CodingKeys: String, CodingKey {
        case settings, agents, settingsPath, projectFiles, recommendedModes
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        settings = try c.decode(AgentHooksSettingsDTO.self, forKey: .settings)
        agents = try c.decode([String: AgentHookInstallStatus].self, forKey: .agents)
        settingsPath = try c.decodeIfPresent(String.self, forKey: .settingsPath)
        projectFiles = (try? c.decodeIfPresent([AgentHookProjectFile].self, forKey: .projectFiles)) ?? nil
        recommendedModes = (try? c.decodeIfPresent([String: String].self, forKey: .recommendedModes)) ?? nil
    }
}

/// A CLAUDE.md / AGENTS.md file and whether it matches its trusted hash.
/// Trusting is CLI-only (`wardex hooks trust <path>`).
struct AgentHookProjectFile: Decodable, Equatable, Sendable, Identifiable {
    let path: String
    let sha256: String?
    /// "trusted" | "modified" | "missing"
    let state: String

    var id: String { path }
}

struct AgentHookFeatureStats: Decodable, Equatable, Sendable {
    let events: Int
    let applied: Int
    let decisions: [String: Int]
    let byMode: [String: Int]?
    let byAgent: [String: Int]?
    let tokensBefore: Int
    let tokensAfter: Int
    let tokensSaved: Int
    let savedRatio: Double?
    let latencyMsAvg: Double?
    let latencyMsMax: Double?
    let latencyMsP50: Double?
    let latencyMsP95: Double?
    // Newer servers only. Decoded leniently: a shape change never hides the
    // whole stats table.
    let invocations: Int?
    let asks: Int?
    let overrideRate: Double?
    let overrides: Int?
    let skipAuto: Int?
    let errors: Int?
    let errorRate: Double?
    let rawOpen: Int?
    let rawOpenRate: Double?
    /// User flags by kind ("wrong_block", "wrong_allow", "helpful").
    let flags: [String: Int]?
    /// On vs holdout sessions; nil when there is no holdout data.
    let holdout: AgentHookHoldout?
    let eligibility: AgentHookEligibility?
    /// Token features only.
    let benefit: AgentHookBenefitFigures?

    private enum CodingKeys: String, CodingKey {
        case events, applied, decisions, byMode, byAgent
        case tokensBefore, tokensAfter, tokensSaved, savedRatio
        case latencyMsAvg, latencyMsMax, latencyMsP50, latencyMsP95
        case invocations, asks, overrideRate, overrides, skipAuto, errors, errorRate
        case rawOpen, rawOpenRate, flags, holdout, eligibility, benefit
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        events = try c.decode(Int.self, forKey: .events)
        applied = try c.decode(Int.self, forKey: .applied)
        decisions = try c.decode([String: Int].self, forKey: .decisions)
        byMode = try c.decodeIfPresent([String: Int].self, forKey: .byMode)
        byAgent = try c.decodeIfPresent([String: Int].self, forKey: .byAgent)
        tokensBefore = try c.decode(Int.self, forKey: .tokensBefore)
        tokensAfter = try c.decode(Int.self, forKey: .tokensAfter)
        tokensSaved = try c.decode(Int.self, forKey: .tokensSaved)
        savedRatio = try c.decodeIfPresent(Double.self, forKey: .savedRatio)
        latencyMsAvg = try c.decodeIfPresent(Double.self, forKey: .latencyMsAvg)
        latencyMsMax = try c.decodeIfPresent(Double.self, forKey: .latencyMsMax)
        latencyMsP50 = try c.decodeIfPresent(Double.self, forKey: .latencyMsP50)
        latencyMsP95 = try c.decodeIfPresent(Double.self, forKey: .latencyMsP95)
        invocations = (try? c.decodeIfPresent(Int.self, forKey: .invocations)) ?? nil
        asks = (try? c.decodeIfPresent(Int.self, forKey: .asks)) ?? nil
        overrideRate = (try? c.decodeIfPresent(Double.self, forKey: .overrideRate)) ?? nil
        overrides = (try? c.decodeIfPresent(Int.self, forKey: .overrides)) ?? nil
        skipAuto = (try? c.decodeIfPresent(Int.self, forKey: .skipAuto)) ?? nil
        errors = (try? c.decodeIfPresent(Int.self, forKey: .errors)) ?? nil
        errorRate = (try? c.decodeIfPresent(Double.self, forKey: .errorRate)) ?? nil
        rawOpen = (try? c.decodeIfPresent(Int.self, forKey: .rawOpen)) ?? nil
        rawOpenRate = (try? c.decodeIfPresent(Double.self, forKey: .rawOpenRate)) ?? nil
        flags = (try? c.decodeIfPresent([String: Int].self, forKey: .flags)) ?? nil
        holdout = (try? c.decodeIfPresent(AgentHookHoldout.self, forKey: .holdout)) ?? nil
        eligibility = (try? c.decodeIfPresent(AgentHookEligibility.self, forKey: .eligibility)) ?? nil
        benefit = (try? c.decodeIfPresent(AgentHookBenefitFigures.self, forKey: .benefit)) ?? nil
    }
}

/// Holdout comparison: sessions with the feature On vs the control group.
struct AgentHookHoldout: Decodable, Equatable, Sendable {
    let on: AgentHookHoldoutArm?
    let holdout: AgentHookHoldoutArm?
}

struct AgentHookHoldoutArm: Decodable, Equatable, Sendable {
    let events: Int?
    let applied: Int?
    let appliedPerEvent: Double?
    let tokensSaved: Double?
    let tokensSavedPerEvent: Double?
}

/// Whether a feature has met the §6.2 bar for turning it On.
struct AgentHookEligibility: Decodable, Equatable, Sendable {
    /// "eligible" | "needs_data" | "tune" | "active"
    let status: String
    let reason: String?
}

/// §6.3 benefit figures for one set of decisions.
struct AgentHookBenefitFigures: Decodable, Equatable, Sendable {
    let tokensSaved: Double?
    let contextTokensSaved: Double?
    let resentTokensAvoided: Double?
    let usdSaved: Double?
    let prefillSecondsSaved: Double?
}

/// §6.3 benefit accounting. The top-level figures are realised (mode "on");
/// `potential` is what shadow / holdout decisions would have saved.
struct AgentHookBenefit: Decodable, Equatable, Sendable {
    let tokensSaved: Double?
    let contextTokensSaved: Double?
    let resentTokensAvoided: Double?
    let usdSaved: Double?
    let prefillSecondsSaved: Double?
    let potential: AgentHookBenefitFigures?
    let assumptions: AgentHookBenefitAssumptions?
}

struct AgentHookBenefitAssumptions: Codable, Equatable, Sendable {
    var turnsRemaining: Double?
    var cacheWriteUsdPerMtok: Double?
    var cacheReadUsdPerMtok: Double?
    var prefillTokPerS: Double?
}

struct AgentHooksStatsDTO: Decodable, Sendable {
    let days: Int
    let enabled: Bool?
    let modes: [String: String]?
    let features: [String: AgentHookFeatureStats]
    let benefit: AgentHookBenefit?
    let dispatchErrors: Int?

    private enum CodingKeys: String, CodingKey {
        case days, enabled, modes, features, benefit, dispatchErrors
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        days = try c.decode(Int.self, forKey: .days)
        enabled = try c.decodeIfPresent(Bool.self, forKey: .enabled)
        modes = try c.decodeIfPresent([String: String].self, forKey: .modes)
        features = try c.decode([String: AgentHookFeatureStats].self, forKey: .features)
        benefit = (try? c.decodeIfPresent(AgentHookBenefit.self, forKey: .benefit)) ?? nil
        dispatchErrors = (try? c.decodeIfPresent(Int.self, forKey: .dispatchErrors)) ?? nil
    }
}

/// POST /admin/api/agent-hooks/flag — the user judges a decision. With
/// `sampleId` the server fills feature / agent / mode from that sample.
struct AgentHookFlagRequest: Encodable, Sendable {
    let feature: String
    /// "wrong_block" | "wrong_allow" | "helpful"
    let kind: String
    var agent: String?
    var sampleId: AnyCodable?
}

/// One stored sample (only recorded when `store_samples` is on). The
/// `sample` body is feature-specific and already redacted by the server.
struct AgentHookSample: Decodable, Sendable {
    /// Opaque sample id, sent back as `sample_id` when flagging.
    let id: AnyCodable?
    let ts: Double?
    let feature: String?
    let agent: String?
    let mode: String?
    let decision: String?
    let tokensBefore: Int?
    let tokensAfter: Int?
    let sample: [String: AnyCodable]?
    /// Existing flag kind on this sample, if any.
    let flag: String?
}

/// GET /admin/api/agent-hooks/samples — `{"store_samples", "samples": [...]}`,
/// newest first; a bare array is accepted too.
struct AgentHookSamplesDTO: Decodable, Sendable {
    let storeSamples: Bool?
    let samples: [AgentHookSample]

    private enum CodingKeys: String, CodingKey { case storeSamples, samples }

    init(from decoder: Decoder) throws {
        if let list = try? decoder.singleValueContainer().decode([AgentHookSample].self) {
            storeSamples = nil
            samples = list
            return
        }
        let c = try decoder.container(keyedBy: CodingKeys.self)
        storeSamples = try? c.decodeIfPresent(Bool.self, forKey: .storeSamples)
        samples = (try? c.decodeIfPresent([AgentHookSample].self, forKey: .samples)) ?? []
    }
}
