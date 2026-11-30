// Agent Hooks screen state. Switches and modes save immediately (the server
// applies them on the next tool call); numeric knobs collect in the draft and
// save with Apply. Stats refresh on a timer while the screen is visible.

import Foundation
import SwiftUI

/// Static description of one hook feature for the UI.
struct AgentHookFeatureInfo: Identifiable, Sendable {
    let id: String
    let code: String
    let title: String
    let detail: String
    let event: String
    let group: Group
    /// What "saved" means for this feature in the stats table.
    let unit: Unit

    enum Unit: Sendable { case tokens, warnings, actions }

    /// Features list grouping (proposal §4).
    enum Group: String, CaseIterable, Identifiable, Sendable {
        // Safety first: it is what the end-to-end runs showed paying off.
        case safety, tokens, cache, llm

        var id: String { rawValue }

        var title: String {
            switch self {
            case .tokens: String(localized: "agent_hooks.group.tokens", defaultValue: "Tokens")
            case .cache: String(localized: "agent_hooks.group.cache", defaultValue: "Cache")
            case .safety: String(localized: "agent_hooks.group.safety", defaultValue: "Safety")
            case .llm: String(localized: "agent_hooks.group.llm", defaultValue: "Local model")
            }
        }
    }

    /// Runs on the optional local-model tier (General → Local model).
    var needsLLM: Bool { group == .llm }

    static let all: [AgentHookFeatureInfo] = [
        // Tokens
        .init(id: "cmd_rewrite", code: "T1",
              title: String(localized: "agent_hooks.feature.cmd_rewrite.title",
                            defaultValue: "Rewrite commands"),
              detail: String(localized: "agent_hooks.feature.cmd_rewrite.detail",
                             defaultValue: "git status → --short, pytest → -q, quiet installs. Simple commands only."),
              event: "PreToolUse · Bash", group: .tokens, unit: .tokens),
        .init(id: "output_compress", code: "T2",
              title: String(localized: "agent_hooks.feature.output_compress.title",
                            defaultValue: "Compress long output"),
              detail: String(localized: "agent_hooks.feature.output_compress.detail",
                             defaultValue: "Logs over the threshold keep head, tail and every error line. Full output is saved for the model."),
              event: "PostToolUse · Bash", group: .tokens, unit: .tokens),
        .init(id: "test_summary", code: "T3",
              title: String(localized: "agent_hooks.feature.test_summary.title",
                            defaultValue: "Summarize test runs"),
              detail: String(localized: "agent_hooks.feature.test_summary.detail",
                             defaultValue: "Long pytest, jest, go test or cargo test logs become counts plus each failure."),
              event: "PostToolUse · Bash", group: .tokens, unit: .tokens),
        .init(id: "read_guard", code: "T4",
              title: String(localized: "agent_hooks.feature.read_guard.title",
                            defaultValue: "Read guard"),
              detail: String(localized: "agent_hooks.feature.read_guard.detail",
                             defaultValue: "Stops whole-file reads of lockfiles, minified and generated files."),
              event: "PreToolUse · Read", group: .tokens, unit: .tokens),
        .init(id: "mcp_trim", code: "T5",
              title: String(localized: "agent_hooks.feature.mcp_trim.title",
                            defaultValue: "Trim MCP results"),
              detail: String(localized: "agent_hooks.feature.mcp_trim.detail",
                             defaultValue: "Large MCP and WebFetch results keep only the useful fields."),
              event: "PostToolUse · MCP", group: .tokens, unit: .tokens),
        // Cache
        .init(id: "model_switch_guard", code: "C1",
              title: String(localized: "agent_hooks.feature.model_switch_guard.title",
                            defaultValue: "Model-switch guard"),
              detail: String(localized: "agent_hooks.feature.model_switch_guard.detail",
                             defaultValue: "Asks before a model switch throws away a warm prompt cache. Claude Code only."),
              event: "PreModelSwitch", group: .cache, unit: .warnings),
        .init(id: "resume_cache_notice", code: "C2",
              title: String(localized: "agent_hooks.feature.resume_cache_notice.title",
                            defaultValue: "Cold-resume notice"),
              detail: String(localized: "agent_hooks.feature.resume_cache_notice.detail",
                             defaultValue: "Shows what resuming a session with an expired cache will re-cache."),
              event: "SessionStart", group: .cache, unit: .warnings),
        // Safety
        .init(id: "bash_risk", code: "S1",
              title: String(localized: "agent_hooks.feature.bash_risk.title",
                            defaultValue: "Risky command check"),
              detail: String(localized: "agent_hooks.feature.bash_risk.detail",
                             defaultValue: "Stops dangerous commands (force push, rm -rf outside the project, curl | sh) and asks on risky ones."),
              event: "PreToolUse · Bash", group: .safety, unit: .actions),
        .init(id: "secret_scan", code: "S2",
              title: String(localized: "agent_hooks.feature.secret_scan.title",
                            defaultValue: "Secret scan"),
              detail: String(localized: "agent_hooks.feature.secret_scan.detail",
                             defaultValue: "Blocks writes that put an API key, token or private key into a file."),
              event: "PreToolUse · Write/Edit", group: .safety, unit: .actions),
        .init(id: "generated_guard", code: "S4",
              title: String(localized: "agent_hooks.feature.generated_guard.title",
                            defaultValue: "Generated-file guard"),
              detail: String(localized: "agent_hooks.feature.generated_guard.detail",
                             defaultValue: "Asks before editing a file marked DO NOT EDIT or @generated."),
              event: "PreToolUse · Write/Edit", group: .safety, unit: .actions),
        .init(id: "auto_dry_run", code: "S5",
              title: String(localized: "agent_hooks.feature.auto_dry_run.title",
                            defaultValue: "Dry run first"),
              detail: String(localized: "agent_hooks.feature.auto_dry_run.detail",
                             defaultValue: "terraform apply → plan, kubectl apply → --dry-run=server, rsync --delete → -n."),
              event: "PreToolUse · Bash", group: .safety, unit: .actions),
        // Local model
        .init(id: "rule_check", code: "S3",
              title: String(localized: "agent_hooks.feature.rule_check.title",
                            defaultValue: "Project rule check"),
              detail: String(localized: "agent_hooks.feature.rule_check.detail",
                             defaultValue: "Nudges when an edit breaks a CLAUDE.md or AGENTS.md rule. Never blocks."),
              event: "PreToolUse · Write/Edit", group: .llm, unit: .actions),
        .init(id: "diff_review", code: "Q1",
              title: String(localized: "agent_hooks.feature.diff_review.title",
                            defaultValue: "Quick diff review"),
              detail: String(localized: "agent_hooks.feature.diff_review.detail",
                             defaultValue: "Flags obvious bugs in an edit. Adds tokens: keep it only if it pays off."),
              event: "PostToolUse · Write/Edit", group: .llm, unit: .actions),
    ]
}

/// Default §6.3 benefit assumptions: turns left in a session, cloud cache
/// prices (USD per million tokens) and local prefill speed.
extension AgentHookBenefitAssumptions {
    static let defaults = AgentHookBenefitAssumptions(
        turnsRemaining: 20,
        cacheWriteUsdPerMtok: 5.0,
        cacheReadUsdPerMtok: 0.20,
        prefillTokPerS: 3000
    )
}

@MainActor
@Observable
final class AgentHooksScreenVM {
    private(set) var loaded: AgentHooksSettingsDTO?
    var draft: AgentHooksSettingsDTO?
    private(set) var agents: [String: AgentHookInstallStatus] = [:]
    private(set) var settingsPath: String?
    /// nil: the server does not report project rule files.
    private(set) var projectFiles: [AgentHookProjectFile]?
    /// Feature → recommended mode. nil: the server can't reset modes.
    private(set) var recommendedModes: [String: String]?
    private(set) var stats: AgentHooksStatsDTO?
    var statsDays: Int = 7
    /// Benefit assumptions sent with every stats query.
    var assumptions = AgentHookBenefitAssumptions.defaults
    private(set) var samples: [AgentHookSample] = []
    /// nil: every feature.
    var samplesFeature: String?

    /// Kill switch (`<base>/agent_hooks.paused`). Read and written as a local
    /// file, like the menu bar item, so it works without the server.
    private(set) var paused = false
    /// Override for tests; otherwise the base dir of agent_hooks.json.
    var basePathOverride: String?

    private(set) var isLoading = false
    private(set) var isSaving = false
    private(set) var busyAgent: String?
    var lastError: String?
    var notice: String?

    /// Numeric knobs differ from the last save. Switches never sit here:
    /// they save as soon as they change.
    var hasPendingChanges: Bool {
        guard let draft, let loaded else { return false }
        return draft != loaded
    }

    // MARK: - Loading

    func load(client: WardexClient) async {
        isLoading = true
        defer { isLoading = false }
        refreshPause()
        do {
            apply(try await client.getAgentHooks())
            lastError = nil
        } catch {
            lastError = error.wardexDescription
        }
        await refreshStats(client: client)
    }

    func refreshStats(client: WardexClient) async {
        // Picks up `wardex hooks pause/resume` from a terminal too.
        refreshPause()
        do {
            stats = try await client.getAgentHookStats(days: statsDays, assumptions: assumptions)
        } catch {
            // Stats are secondary; keep the last ones and stay quiet.
        }
        if storeSamples {
            await refreshSamples(client: client)
        } else {
            samples = []
        }
    }

    func refreshSamples(client: WardexClient) async {
        do {
            samples = try await client.getAgentHookSamples(feature: samplesFeature, limit: 50).samples
        } catch {
            // Older servers have no samples endpoint.
            samples = []
        }
    }

    func apply(_ snapshot: AgentHooksSnapshotDTO) {
        loaded = snapshot.settings
        draft = snapshot.settings
        agents = snapshot.agents
        settingsPath = snapshot.settingsPath
        projectFiles = snapshot.projectFiles
        recommendedModes = snapshot.recommendedModes
        refreshPause()
    }

    // MARK: - Kill switch

    /// The server's base dir when it reported agent_hooks.json's path,
    /// else the app's own (they only differ with a custom WARDEX_BASE_PATH).
    var basePath: String {
        if let basePathOverride { return basePathOverride }
        if let settingsPath {
            return (settingsPath as NSString).deletingLastPathComponent
        }
        return AppConfig.currentBasePath()
    }

    func refreshPause() {
        paused = AgentHooksPauseSwitch.isPaused(basePath: basePath)
    }

    func setPaused(_ value: Bool) {
        do {
            try AgentHooksPauseSwitch.setPaused(value, basePath: basePath)
            lastError = nil
        } catch {
            lastError = error.wardexDescription
        }
        refreshPause()
        NotificationCenter.default.post(name: .agentHooksPauseDidChange, object: nil)
    }

    // MARK: - Saving

    func save(client: WardexClient) async {
        guard let draft else { return }
        isSaving = true
        defer { isSaving = false }
        do {
            let snapshot = try await client.saveAgentHooks(draft)
            // Keep unsaved numeric edits that the user is still typing.
            loaded = snapshot.settings
            agents = snapshot.agents
            settingsPath = snapshot.settingsPath
            self.draft = snapshot.settings
            lastError = nil
        } catch {
            lastError = error.wardexDescription
        }
    }

    /// Change one setting and save it right away (switches and modes).
    func update(client: WardexClient, _ change: @escaping (inout AgentHooksSettingsDTO) -> Void) {
        guard var settings = loaded else { return }
        change(&settings)
        if var current = draft {
            change(&current)
            draft = current
        }
        Task {
            isSaving = true
            defer { isSaving = false }
            do {
                let snapshot = try await client.saveAgentHooks(settings)
                loaded = snapshot.settings
                agents = snapshot.agents
                if var current = draft {
                    // Re-apply the change on top of any numeric edits.
                    change(&current)
                    draft = current
                }
                lastError = nil
            } catch {
                lastError = error.wardexDescription
                draft = loaded
            }
        }
    }

    func revert() {
        draft = loaded
    }

    // MARK: - Agents

    func setInstalled(client: WardexClient, agent: String, installed: Bool) async {
        busyAgent = agent
        defer { busyAgent = nil }
        do {
            let snapshot = installed
                ? try await client.installAgentHooks(agent: agent)
                : try await client.uninstallAgentHooks(agent: agent)
            agents = snapshot.agents
            if installed, agent == "codex" {
                notice = String(localized: "agent_hooks.notice.codex_trust",
                                defaultValue: "Open Codex and approve the new hooks in /hooks.")
            } else if installed {
                notice = String(localized: "agent_hooks.notice.claude_restart",
                                defaultValue: "Hooks installed. Start a new Claude Code session to load them.")
            } else {
                notice = nil
            }
            lastError = nil
        } catch {
            lastError = error.wardexDescription
        }
    }

    // MARK: - Flags

    /// Record that a feature got a decision wrong (§6.1 `user_flags`).
    func flag(client: WardexClient, feature: String, kind: String,
              agent: String? = nil, sampleId: AnyCodable? = nil) async {
        do {
            try await client.flagAgentHookDecision(
                AgentHookFlagRequest(feature: feature, kind: kind, agent: agent, sampleId: sampleId))
            notice = String(localized: "agent_hooks.notice.flagged",
                            defaultValue: "Flag recorded. It counts toward this feature's status in Effect.")
            lastError = nil
            await refreshStats(client: client)
        } catch {
            lastError = error.wardexDescription
        }
    }

    // MARK: - Bindings helpers

    func mode(of feature: String) -> String {
        draft?.features[feature]?.mode ?? "off"
    }

    /// Features of a group the server knows about. Older servers report
    /// fewer features; those rows are hidden rather than shown as Off.
    func features(in group: AgentHookFeatureInfo.Group) -> [AgentHookFeatureInfo] {
        AgentHookFeatureInfo.all.filter { $0.group == group && isKnown($0.id) }
    }

    var knownFeatures: [AgentHookFeatureInfo] {
        AgentHookFeatureInfo.all.filter { isKnown($0.id) }
    }

    func isKnown(_ feature: String) -> Bool {
        guard let features = loaded?.features, !features.isEmpty else { return true }
        return features[feature] != nil
    }

    /// The server supports the local-model tier (S3, Q1).
    var supportsLLM: Bool { loaded?.llm != nil }

    var llmEnabled: Bool { draft?.llm?.enabled ?? false }

    var storeSamples: Bool { draft?.storeSamples ?? false }

    /// Binding into the draft's LLM block (saved with Apply).
    func llmModelBinding() -> Binding<String> {
        Binding(
            get: { self.draft?.llm?.model ?? "" },
            set: { newValue in
                guard var draft = self.draft else { return }
                var llm = draft.llm ?? AgentHookLLMConfig()
                llm.model = newValue
                draft.llm = llm
                self.draft = draft
            }
        )
    }

    func llmMaxTokensBinding() -> Binding<Int> {
        Binding(
            get: { self.draft?.llm?.maxTokens ?? 256 },
            set: { newValue in
                guard var draft = self.draft else { return }
                var llm = draft.llm ?? AgentHookLLMConfig()
                // Server clamps to 16…4096; mirror it so the field shows what is saved.
                llm.maxTokens = min(4096, max(16, newValue))
                draft.llm = llm
                self.draft = draft
            }
        )
    }

    /// Binding into one benefit assumption; a change re-queries stats.
    func assumptionBinding(
        client: WardexClient, _ key: WritableKeyPath<AgentHookBenefitAssumptions, Double?>
    ) -> Binding<Double> {
        Binding(
            get: { self.assumptions[keyPath: key] ?? AgentHookBenefitAssumptions.defaults[keyPath: key] ?? 0 },
            set: { newValue in
                let value = max(0, newValue)
                guard self.assumptions[keyPath: key] != value else { return }
                self.assumptions[keyPath: key] = value
                Task { await self.refreshStats(client: client) }
            }
        )
    }

    func resetAssumptions(client: WardexClient) {
        assumptions = .defaults
        Task { await refreshStats(client: client) }
    }

    func setMode(client: WardexClient, feature: String, mode: String) {
        update(client: client) { settings in
            var config = settings.features[feature] ?? AgentHookFeatureConfig()
            config.mode = mode
            settings.features[feature] = config
        }
    }

    /// The recommended mode of a feature, when the server reports one.
    func recommendedMode(of feature: String) -> String? {
        recommendedModes?[feature]
    }

    /// Known features whose saved mode differs from the recommended one.
    var featuresOffRecommended: [AgentHookFeatureInfo] {
        guard let recommendedModes, let features = loaded?.features else { return [] }
        return knownFeatures.filter { info in
            guard let recommended = recommendedModes[info.id],
                  let mode = features[info.id]?.mode else { return false }
            return mode != recommended
        }
    }

    /// Server-side reset of every feature mode to the recommended one. The
    /// master switch, knobs, projects, token and installed hooks stay as they
    /// are; unsaved numeric edits in the draft are kept.
    func resetModes(client: WardexClient) async {
        isSaving = true
        defer { isSaving = false }
        do {
            let snapshot = try await client.resetAgentHookModes()
            loaded = snapshot.settings
            agents = snapshot.agents
            recommendedModes = snapshot.recommendedModes ?? recommendedModes
            if var current = draft {
                for (feature, config) in snapshot.settings.features {
                    current.features[feature, default: config].mode = config.mode
                }
                draft = current
            } else {
                draft = snapshot.settings
            }
            notice = String(localized: "agent_hooks.notice.modes_reset",
                            defaultValue: "Features reset to the recommended modes.")
            lastError = nil
        } catch {
            lastError = error.wardexDescription
        }
    }

    func setAllModes(client: WardexClient, mode: String) {
        let llm = llmEnabled
        update(client: client) { settings in
            for info in AgentHookFeatureInfo.all where settings.features[info.id] != nil {
                // Leave LLM features alone while the local-model tier is off.
                if info.needsLLM, !llm { continue }
                var config = settings.features[info.id] ?? AgentHookFeatureConfig()
                config.mode = mode
                settings.features[info.id] = config
            }
        }
    }

    /// Binding into a numeric knob of the draft (saved with Apply).
    func intBinding(_ feature: String, _ key: WritableKeyPath<AgentHookFeatureConfig, Int?>) -> Binding<Int> {
        Binding(
            get: { self.draft?.features[feature]?[keyPath: key] ?? 0 },
            set: { newValue in
                guard var draft = self.draft else { return }
                var config = draft.features[feature] ?? AgentHookFeatureConfig()
                config[keyPath: key] = max(0, newValue)
                draft.features[feature] = config
                self.draft = draft
            }
        )
    }

    func doubleBinding(_ feature: String, _ key: WritableKeyPath<AgentHookFeatureConfig, Double?>) -> Binding<Double> {
        Binding(
            get: { self.draft?.features[feature]?[keyPath: key] ?? 0 },
            set: { newValue in
                guard var draft = self.draft else { return }
                var config = draft.features[feature] ?? AgentHookFeatureConfig()
                config[keyPath: key] = max(0, newValue)
                draft.features[feature] = config
                self.draft = draft
            }
        )
    }

    // MARK: - Projects

    func addProject(client: WardexClient, path: String) {
        update(client: client) { settings in
            guard !settings.projects.contains(where: { $0.path == path }) else { return }
            settings.projects.append(AgentHookProject(path: path, features: [:]))
        }
    }

    func removeProject(client: WardexClient, path: String) {
        update(client: client) { settings in
            settings.projects.removeAll { $0.path == path }
        }
    }

    /// "inherit" removes the override; otherwise sets the project's mode.
    func setProjectMode(client: WardexClient, path: String, feature: String, mode: String) {
        update(client: client) { settings in
            guard let index = settings.projects.firstIndex(where: { $0.path == path }) else { return }
            var features = settings.projects[index].features ?? [:]
            if mode == "inherit" {
                features.removeValue(forKey: feature)
            } else {
                features[feature] = AgentHookFeatureConfig(mode: mode)
            }
            settings.projects[index].features = features
        }
    }

    func projectMode(path: String, feature: String) -> String {
        draft?.projects.first(where: { $0.path == path })?.features?[feature]?.mode ?? "inherit"
    }
}
