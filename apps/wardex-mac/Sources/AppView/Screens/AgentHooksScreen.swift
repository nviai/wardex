// Agent Hooks — configure the Claude Code / Codex hooks Wardex serves, install
// them into each agent's config, and see what every feature earns.
//
// Sections:
//   • General   — master switch, pause (kill switch), failure policy,
//                 metrics, samples, holdout, local-model tier.
//   • Agents    — install/remove the hooks block per agent, per-agent switch.
//   • Features  — off / shadow / on for each feature, grouped (saves immediately).
//   • Effect    — measured events, tokens saved, eligibility and overrides per
//                 feature, plus the benefit estimate (§6.3).
//   • Samples   — recent redacted decisions (only with Store samples on).
//   • Tuning    — numeric knobs (saved with Apply).
//   • Projects  — per-folder mode overrides.
//
// Settings live in <base>/agent_hooks.json; the server re-reads it on the
// next hook call, so nothing here needs a restart.

import AppKit
import SwiftUI

struct AgentHooksScreen: View {
    @Environment(AppServices.self) private var services
    @State private var vm = AgentHooksScreenVM()

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            if vm.draft != nil {
                GeneralSection(vm: vm)
                AgentsSection(vm: vm)
                FeaturesSection(vm: vm)
                EffectSection(vm: vm)
                BenefitSection(vm: vm)
                if vm.storeSamples {
                    SamplesSection(vm: vm)
                }
                TuningSection(vm: vm)
                ProjectsSection(vm: vm)
            } else if vm.isLoading {
                ProgressView()
                    .controlSize(.small)
                    .frame(maxWidth: .infinity)
                    .padding(40)
            }

            FooterBar(hint: vm.notice ?? vm.settingsPath.map {
                String(localized: "agent_hooks.footer.path",
                       defaultValue: "Saved to \($0). Changes apply on the next tool call.")
            }, error: vm.lastError) {
                if vm.hasPendingChanges {
                    Button(String(localized: "common.revert", defaultValue: "Revert")) {
                        vm.revert()
                    }
                    .buttonStyle(.wardex(.normal))
                }
                Button(String(localized: "agent_hooks.button.apply", defaultValue: "Apply")) {
                    Task { await vm.save(client: services.client) }
                }
                .buttonStyle(.wardex(.primary))
                .disabled(!vm.hasPendingChanges || vm.isSaving)
            }
        }
        .onReceive(NotificationCenter.default.publisher(for: .agentHooksPauseDidChange)) { _ in
            vm.refreshPause()
        }
        .task {
            await vm.load(client: services.client)
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(5))
                if Task.isCancelled { break }
                await vm.refreshStats(client: services.client)
            }
        }
    }
}

// MARK: - General

private struct GeneralSection: View {
    @Bindable var vm: AgentHooksScreenVM
    @Environment(AppServices.self) private var services

    var body: some View {
        SectionHeader(
            String(localized: "agent_hooks.section.general", defaultValue: "Agent Hooks"),
            subtitle: String(localized: "agent_hooks.section.general.subtitle",
                             defaultValue: "A safety net for Claude Code and Codex: asks before risky commands like git clean -fdx, blocks API keys written into files, and trims long logs. In tests with real Claude Code, tasks finished more often (Opus 91% → 100%, Sonnet 82% → 95%). Shadow measures without changing anything.")
        )
        ListGroup {
            Row(label: String(localized: "agent_hooks.row.enabled", defaultValue: "Enable agent hooks"),
                sublabel: String(localized: "agent_hooks.row.enabled.sub",
                                 defaultValue: "Off: every hook answers \"no opinion\" and nothing is recorded.")) {
                RowSwitch(isOn: Binding(
                    get: { vm.draft?.enabled ?? false },
                    set: { value in vm.update(client: services.client) { $0.enabled = value } }
                ))
            }
            Row(label: String(localized: "agent_hooks.row.paused", defaultValue: "Pause agent hooks"),
                sublabel: String(localized: "agent_hooks.row.paused.sub",
                                 defaultValue: "Kill switch, also in the menu bar. Hooks stop acting at once, even with Wardex stopped, and your settings stay as they are. If Wardex is stuck rather than stopped, some hooks still wait up to 10 s each; restart Wardex.")) {
                RowSwitch(isOn: Binding(
                    get: { vm.paused },
                    set: { value in vm.setPaused(value) }
                ))
            }
            Row(label: String(localized: "agent_hooks.row.fail_policy", defaultValue: "If Wardex is unreachable"),
                sublabel: String(localized: "agent_hooks.row.fail_policy.sub",
                                 defaultValue: "Allow: the agent goes on without hooks; a stuck Wardex delays each hook up to 10 s. Block: tool calls stop until Wardex is back, unless hooks are paused.")) {
                Segmented(
                    selection: Binding(
                        get: { vm.draft?.failPolicy ?? "open" },
                        set: { value in vm.update(client: services.client) { $0.failPolicy = value } }
                    ),
                    options: [
                        ("open", String(localized: "agent_hooks.fail.open", defaultValue: "Allow")),
                        ("closed", String(localized: "agent_hooks.fail.closed", defaultValue: "Block")),
                    ]
                )
                .frame(width: 160)
            }
            Row(label: String(localized: "agent_hooks.row.metrics", defaultValue: "Record effect"),
                sublabel: String(localized: "agent_hooks.row.metrics.sub",
                                 defaultValue: "Hourly counts, estimated tokens and latency in hooks.sqlite3. No commands or output."),
                isLast: lastRow == .metrics) {
                RowSwitch(isOn: Binding(
                    get: { vm.draft?.metricsEnabled ?? true },
                    set: { value in vm.update(client: services.client) { $0.metricsEnabled = value } }
                ))
            }
            if vm.draft?.storeSamples != nil {
                Row(label: String(localized: "agent_hooks.row.store_samples", defaultValue: "Store samples"),
                    sublabel: String(localized: "agent_hooks.row.store_samples.sub",
                                     defaultValue: "Keeps the last 100 decisions per feature (command, sizes, rule) to debug rules. Stays on this Mac; secrets are masked and file contents are never stored."),
                    isLast: lastRow == .samples) {
                    RowSwitch(isOn: Binding(
                        get: { vm.storeSamples },
                        set: { value in vm.update(client: services.client) { $0.storeSamples = value } }
                    ))
                }
            }
            if vm.draft?.holdoutPercent != nil {
                Row(label: String(localized: "agent_hooks.row.holdout", defaultValue: "Holdout"),
                    sublabel: String(localized: "agent_hooks.row.holdout.sub",
                                     defaultValue: "Share of sessions that keep every On feature in Shadow, as a control group for Effect."),
                    isLast: lastRow == .holdout) {
                    HStack(spacing: 6) {
                        Text("\(vm.draft?.holdoutPercent ?? 0)%")
                            .font(.wardexMono(DesignTokens.FontSize.callout))
                            .monospacedDigit()
                            .frame(minWidth: 36, alignment: .trailing)
                        Stepper("", value: Binding(
                            get: { vm.draft?.holdoutPercent ?? 0 },
                            set: { value in
                                vm.update(client: services.client) { $0.holdoutPercent = min(50, max(0, value)) }
                            }
                        ), in: 0...50, step: 5)
                        .labelsHidden()
                        .controlSize(.small)
                    }
                }
            }
            if vm.supportsLLM {
                Row(label: String(localized: "agent_hooks.row.llm", defaultValue: "Local model checks"),
                    sublabel: String(localized: "agent_hooks.row.llm.sub",
                                     defaultValue: "Lets S3 and Q1 ask a local model. Never loads a model over the one your agent is using."),
                    isLast: lastRow == .llm) {
                    RowSwitch(isOn: Binding(
                        get: { vm.llmEnabled },
                        set: { value in
                            vm.update(client: services.client) { settings in
                                var llm = settings.llm ?? AgentHookLLMConfig()
                                llm.enabled = value
                                settings.llm = llm
                            }
                        }
                    ))
                }
                if vm.llmEnabled {
                    Row(label: String(localized: "agent_hooks.row.llm_model", defaultValue: "Model"),
                        sublabel: String(localized: "agent_hooks.row.llm_model.sub",
                                         defaultValue: "Empty: use a model that is already loaded. Click Apply to save.")) {
                        TextField(String(localized: "agent_hooks.row.llm_model.placeholder",
                                         defaultValue: "Any loaded model"),
                                  text: vm.llmModelBinding())
                            .textFieldStyle(.roundedBorder)
                            .font(.wardexMono(DesignTokens.FontSize.callout))
                            .frame(width: .controlWide)
                    }
                    Row(label: String(localized: "agent_hooks.row.llm_max_tokens", defaultValue: "Answer length"),
                        sublabel: String(localized: "agent_hooks.row.llm_max_tokens.sub",
                                         defaultValue: "Upper bound for each check's reply (16–4096)."),
                        isLast: true) {
                        NumberField(value: vm.llmMaxTokensBinding(), suffix: "tokens")
                    }
                }
            }
        }
    }

    private enum LastRow { case metrics, samples, holdout, llm, llmDetails }

    /// Which row closes the group, given what the server supports.
    private var lastRow: LastRow {
        if vm.supportsLLM { return vm.llmEnabled ? .llmDetails : .llm }
        if vm.draft?.holdoutPercent != nil { return .holdout }
        if vm.draft?.storeSamples != nil { return .samples }
        return .metrics
    }
}

// MARK: - Agents

private struct AgentsSection: View {
    @Bindable var vm: AgentHooksScreenVM
    @Environment(AppServices.self) private var services
    @Environment(\.wardexTheme) private var theme

    private let rows: [(id: String, key: String, name: String)] = [
        ("claude", "claude_code", "Claude Code"),
        ("codex", "codex", "Codex"),
    ]

    var body: some View {
        SectionHeader(
            String(localized: "agent_hooks.section.agents", defaultValue: "Agents"),
            subtitle: String(localized: "agent_hooks.section.agents.subtitle",
                             defaultValue: "Install adds Wardex's hooks to the agent's user config and keeps a backup. Other hooks in the file are left alone.")
        )
        ListGroup {
            ForEach(Array(rows.enumerated()), id: \.element.id) { index, row in
                let status = vm.agents[row.id]
                Row(label: row.name,
                    sublabel: sublabel(status),
                    warning: status?.error,
                    isLast: index == rows.count - 1) {
                    HStack(spacing: 8) {
                        StatusPill(status: .custom(
                            color: status?.installed == true ? theme.greenDot : theme.textTertiary,
                            label: status?.installed == true
                                ? String(localized: "agent_hooks.agent.installed", defaultValue: "Installed")
                                : String(localized: "agent_hooks.agent.not_installed", defaultValue: "Not installed"),
                            fillBg: true
                        ))
                        Button(status?.installed == true
                               ? String(localized: "agent_hooks.agent.remove", defaultValue: "Remove")
                               : String(localized: "agent_hooks.agent.install", defaultValue: "Install")) {
                            Task {
                                await vm.setInstalled(client: services.client, agent: row.id,
                                                      installed: status?.installed != true)
                            }
                        }
                        .buttonStyle(.wardex(.normal, size: .small))
                        .disabled(vm.busyAgent != nil)
                        RowSwitch(isOn: Binding(
                            get: { vm.draft?.agents[row.key] ?? true },
                            set: { value in vm.update(client: services.client) { $0.agents[row.key] = value } }
                        ))
                        .help(String(localized: "agent_hooks.agent.switch.help",
                                     defaultValue: "Answer this agent's hooks. Off keeps the hooks installed but inactive."))
                    }
                }
            }
        }
    }

    private func sublabel(_ status: AgentHookInstallStatus?) -> String {
        guard let status else { return "" }
        if status.installed, status.complete == false {
            return status.path + " · " + String(localized: "agent_hooks.agent.partial",
                                                 defaultValue: "partial, reinstall to update")
        }
        return status.path
    }
}

// MARK: - Features

private struct FeaturesSection: View {
    @Bindable var vm: AgentHooksScreenVM
    @Environment(AppServices.self) private var services
    @State private var confirmReset = false

    var body: some View {
        let offRecommended = vm.featuresOffRecommended
        SectionHeader(
            String(localized: "agent_hooks.section.features", defaultValue: "Features"),
            subtitle: String(localized: "agent_hooks.section.features.subtitle",
                             defaultValue: "Off: unused. Shadow: measure what it would do. On: enforce. Turn a feature on once Effect shows it earns its keep.")
        ) {
            HStack(spacing: 12) {
                if vm.recommendedModes != nil {
                    Button(String(localized: "agent_hooks.features.reset",
                                  defaultValue: "Reset to recommended")) {
                        confirmReset = true
                    }
                    .buttonStyle(.wardex(.normal))
                    .disabled(offRecommended.isEmpty || vm.isSaving)
                    .help(offRecommended.isEmpty
                          ? String(localized: "agent_hooks.features.reset.none",
                                   defaultValue: "Every feature already uses its recommended mode.")
                          : String(localized: "agent_hooks.features.reset.some",
                                   defaultValue: "Differs from recommended: \(offRecommended.map(\.code).joined(separator: ", "))"))
                }
                Menu(String(localized: "agent_hooks.features.set_all", defaultValue: "Set all")) {
                    ForEach(modeOptions, id: \.value) { option in
                        Button(option.label) { vm.setAllModes(client: services.client, mode: option.value) }
                    }
                }
                .menuStyle(.borderlessButton)
                .fixedSize()
            }
        }
        .confirmationDialog(
            String(localized: "agent_hooks.features.reset.confirm.title",
                   defaultValue: "Reset features to the recommended modes?"),
            isPresented: $confirmReset
        ) {
            Button(String(localized: "agent_hooks.features.reset.confirm.button",
                          defaultValue: "Reset")) {
                Task { await vm.resetModes(client: services.client) }
            }
            Button(String(localized: "common.cancel", defaultValue: "Cancel"), role: .cancel) {}
        } message: {
            Text(String(localized: "agent_hooks.features.reset.confirm.message",
                        defaultValue: "Changes \(offRecommended.map(\.code).joined(separator: ", ")). The master switch, thresholds, project overrides and installed hooks stay as they are."))
        }
        VStack(alignment: .leading, spacing: 0) {
            ForEach(AgentHookFeatureInfo.Group.allCases) { group in
                let features = vm.features(in: group)
                if !features.isEmpty {
                    FeatureGroup(vm: vm, group: group, features: features)
                }
            }
        }
        .disabled(vm.draft?.enabled != true)
        .opacity(vm.draft?.enabled == true ? 1 : 0.55)
    }
}

/// One group of features (Tokens, Cache, Safety, Local model).
private struct FeatureGroup: View {
    @Bindable var vm: AgentHooksScreenVM
    let group: AgentHookFeatureInfo.Group
    let features: [AgentHookFeatureInfo]

    @Environment(AppServices.self) private var services
    @Environment(\.wardexTheme) private var theme

    /// LLM features stay greyed until the local-model tier is on.
    private var llmBlocked: Bool { group == .llm && !vm.llmEnabled }

    var body: some View {
        HStack(spacing: 6) {
            Text(group.title)
                .font(.wardexText(DesignTokens.FontSize.caption, weight: .semibold))
                .foregroundStyle(theme.textTertiary)
                .textCase(.uppercase)
            if llmBlocked {
                Text(String(localized: "agent_hooks.group.llm.off",
                            defaultValue: "Turn on Local model checks in General to use these."))
                    .font(.wardexText(DesignTokens.FontSize.caption))
                    .foregroundStyle(theme.textTertiary)
            }
        }
        .padding(.horizontal, 28)
        .padding(.top, 6)
        .padding(.bottom, 4)
        ListGroup {
            ForEach(Array(features.enumerated()), id: \.element.id) { index, info in
                Row(label: "\(info.code)  \(info.title)",
                    sublabel: sublabel(info),
                    isLast: index == features.count - 1) {
                    Segmented(
                        selection: Binding(
                            get: { vm.mode(of: info.id) },
                            set: { vm.setMode(client: services.client, feature: info.id, mode: $0) }
                        ),
                        options: modeOptions.map { ($0.value, $0.label) }
                    )
                    .frame(width: 190)
                }
            }
        }
        .disabled(llmBlocked)
        .opacity(llmBlocked ? 0.55 : 1)
    }

    /// Notes the recommended mode when the saved one differs from it.
    private func sublabel(_ info: AgentHookFeatureInfo) -> String {
        let base = "\(info.event) · \(info.detail)"
        guard let recommended = vm.recommendedMode(of: info.id),
              recommended != vm.mode(of: info.id) else { return base }
        let label = modeOptions.first { $0.value == recommended }?.label ?? recommended
        return base + " " + String(localized: "agent_hooks.feature.recommended",
                                   defaultValue: "(Recommended: \(label).)")
    }
}

private let modeOptions: [(value: String, label: String)] = [
    ("off", String(localized: "agent_hooks.mode.off", defaultValue: "Off")),
    ("shadow", String(localized: "agent_hooks.mode.shadow", defaultValue: "Shadow")),
    ("on", String(localized: "agent_hooks.mode.on", defaultValue: "On")),
]

// MARK: - Effect

private struct EffectSection: View {
    @Bindable var vm: AgentHooksScreenVM
    @Environment(AppServices.self) private var services
    @Environment(\.wardexTheme) private var theme

    var body: some View {
        SectionHeader(
            String(localized: "agent_hooks.section.effect", defaultValue: "Effect"),
            subtitle: String(localized: "agent_hooks.section.effect.subtitle",
                             defaultValue: "Measured on this Mac. Tokens are estimated (bytes ÷ 4). Shadow rows show what the feature would have saved.")
        ) {
            Segmented(
                selection: Binding(
                    get: { vm.statsDays },
                    set: { days in
                        vm.statsDays = days
                        Task { await vm.refreshStats(client: services.client) }
                    }
                ),
                options: [(1, "24h"), (7, "7d"), (30, "30d")]
            )
            .frame(width: 150)
        }
        ListGroup {
            FreeRow {
                Grid(alignment: .leading, horizontalSpacing: 14, verticalSpacing: 8) {
                    GridRow {
                        header(String(localized: "agent_hooks.effect.feature", defaultValue: "Feature"))
                        header(String(localized: "agent_hooks.effect.events", defaultValue: "Calls"))
                            .gridColumnAlignment(.trailing)
                        header(String(localized: "agent_hooks.effect.applied", defaultValue: "Acted"))
                            .gridColumnAlignment(.trailing)
                        header(String(localized: "agent_hooks.effect.saved", defaultValue: "Saved"))
                            .gridColumnAlignment(.trailing)
                        header(String(localized: "agent_hooks.effect.guard", defaultValue: "Guard"))
                        header(String(localized: "agent_hooks.effect.p95", defaultValue: "p95"))
                            .gridColumnAlignment(.trailing)
                        header(String(localized: "agent_hooks.effect.overrides", defaultValue: "Overrides"))
                            .gridColumnAlignment(.trailing)
                        header(String(localized: "agent_hooks.effect.status", defaultValue: "Status"))
                        Color.clear.frame(width: 1, height: 1)
                    }
                    Divider().gridCellUnsizedAxes(.horizontal)
                    ForEach(vm.knownFeatures) { info in
                        let s = vm.stats?.features[info.id]
                        GridRow {
                            VStack(alignment: .leading, spacing: 1) {
                                Text("\(info.code)  \(info.title)")
                                    .font(.wardexText(DesignTokens.FontSize.callout, weight: .medium))
                                if let line = holdoutLine(s?.holdout) {
                                    Text(line)
                                        .font(.wardexText(DesignTokens.FontSize.caption))
                                        .foregroundStyle(theme.textTertiary)
                                        .help(String(localized: "agent_hooks.effect.holdout.help",
                                                     defaultValue: "Per call, sessions with the feature On vs the holdout control group."))
                                }
                            }
                            mono(s.map { $0.events.formatted() } ?? "–")
                            mono(s.map { $0.applied.formatted() } ?? "–")
                            mono(saved(info, s))
                                .foregroundStyle((s?.tokensSaved ?? 0) > 0 ? theme.successText : theme.text)
                            Text(guardText(info, s))
                                .font(.wardexText(DesignTokens.FontSize.subheadline))
                                .foregroundStyle(theme.textSecondary)
                            mono(s?.latencyMsP95.map { String(format: "%.1f ms", $0) } ?? "–")
                            mono(overridesText(s))
                                .help(String(localized: "agent_hooks.effect.overrides.help",
                                             defaultValue: "Share of asks the user let through anyway, plus decisions flagged as wrong. High means the rule is too strict."))
                            eligibilityBadge(s?.eligibility)
                            FlagMenu(vm: vm, feature: info.id)
                        }
                    }
                }
            }
            FreeRow(isLast: true) {
                Text(totalLine)
                    .font(.wardexText(DesignTokens.FontSize.subheadline))
                    .foregroundStyle(theme.textSecondary)
            }
        }
    }

    private var totalLine: String {
        let features = vm.stats?.features.values.map { $0 } ?? []
        let saved = features.reduce(0) { $0 + $1.tokensSaved }
        let calls = features.reduce(0) { $0 + $1.events }
        if calls == 0 {
            return String(localized: "agent_hooks.effect.empty",
                          defaultValue: "No hook calls yet. Install the hooks for an agent and run a session.")
        }
        return String(localized: "agent_hooks.effect.total",
                      defaultValue: "\(calls.formatted()) hook calls · ~\(saved.formatted()) tokens kept out of the context window.")
    }

    private func holdoutLine(_ holdout: AgentHookHoldout?) -> String? {
        guard let on = holdout?.on, let control = holdout?.holdout else { return nil }
        func per(_ arm: AgentHookHoldoutArm) -> String {
            if let tokens = arm.tokensSavedPerEvent, tokens > 0 { return String(format: "%.0f tok", tokens) }
            if let applied = arm.appliedPerEvent { return String(format: "%.0f%% acted", applied * 100) }
            return "–"
        }
        return String(localized: "agent_hooks.effect.holdout",
                      defaultValue: "On \(per(on)) vs holdout \(per(control)) per call")
    }

    private func overridesText(_ s: AgentHookFeatureStats?) -> String {
        guard let s else { return "–" }
        var parts: [String] = []
        if let rate = s.overrideRate {
            parts.append(String(format: "%.0f%%", rate * 100))
        } else if let overrides = s.overrides, overrides > 0 {
            parts.append(overrides.formatted())
        }
        let flagged = s.flags?.values.reduce(0, +) ?? 0
        if flagged > 0 {
            parts.append(String(localized: "agent_hooks.effect.flags", defaultValue: "\(flagged) flagged"))
        }
        return parts.isEmpty ? "–" : parts.joined(separator: " · ")
    }

    @ViewBuilder
    private func eligibilityBadge(_ eligibility: AgentHookEligibility?) -> some View {
        if let eligibility {
            StatusPill(status: .custom(
                color: eligibilityColor(eligibility.status),
                label: eligibilityLabel(eligibility.status),
                fillBg: true
            ))
            .help(eligibility.reason ?? "")
        } else {
            Text("")
        }
    }

    private func eligibilityColor(_ status: String) -> Color {
        switch status {
        case "eligible": theme.greenDot
        case "tune": theme.amberDot
        case "active": theme.blueDot
        default: theme.textTertiary
        }
    }

    private func eligibilityLabel(_ status: String) -> String {
        switch status {
        case "eligible": String(localized: "agent_hooks.eligibility.eligible", defaultValue: "Ready for On")
        case "needs_data": String(localized: "agent_hooks.eligibility.needs_data", defaultValue: "Needs data")
        case "tune": String(localized: "agent_hooks.eligibility.tune", defaultValue: "Tune")
        case "active": String(localized: "agent_hooks.eligibility.active", defaultValue: "Active")
        default: status
        }
    }

    private func header(_ text: String) -> some View {
        Text(text)
            .font(.wardexText(DesignTokens.FontSize.caption, weight: .semibold))
            .foregroundStyle(theme.textTertiary)
            .textCase(.uppercase)
    }

    private func mono(_ text: String) -> some View {
        Text(text)
            .font(.wardexMono(DesignTokens.FontSize.callout))
            .monospacedDigit()
    }

    private func saved(_ info: AgentHookFeatureInfo, _ s: AgentHookFeatureStats?) -> String {
        guard let s else { return "–" }
        switch info.unit {
        case .warnings:
            let shown = (s.decisions["ask"] ?? 0) + (s.decisions["warn"] ?? 0) + (s.decisions["notice"] ?? 0)
            return shown == 0 ? "–" : String(localized: "agent_hooks.effect.warnings",
                                             defaultValue: "\(shown) shown")
        case .tokens:
            guard s.tokensSaved > 0 else { return s.applied > 0 && info.id == "cmd_rewrite" ? "see bench" : "–" }
            let ratio = s.savedRatio.map { String(format: " (%.0f%%)", $0 * 100) } ?? ""
            return s.tokensSaved.formatted() + ratio
        case .actions:
            return "–"
        }
    }

    private func guardText(_ info: AgentHookFeatureInfo, _ s: AgentHookFeatureStats?) -> String {
        guard let s else { return "" }
        switch info.id {
        case "output_compress":
            let opens = s.rawOpen ?? s.decisions["raw_open"] ?? 0
            return String(localized: "agent_hooks.guard.raw_open",
                          defaultValue: "\(opens) full-output reads")
        case "cmd_rewrite":
            let skipped = s.skipAuto ?? s.decisions["skip_auto"] ?? 0
            return skipped > 0
                ? String(localized: "agent_hooks.guard.skip_auto", defaultValue: "\(skipped) skipped in auto mode")
                : ""
        case "read_guard":
            let denied = s.decisions["deny"] ?? 0
            return String(localized: "agent_hooks.guard.denied", defaultValue: "\(denied) reads stopped")
        default:
            guard info.unit == .actions else { return "" }
            // Safety and LLM features: the most frequent non-trivial decisions.
            let quiet: Set<String> = ["noop", "allow", "override", "skip", "error", "timeout"]
            let top = s.decisions
                .filter { !quiet.contains($0.key) && $0.value > 0 }
                .sorted { $0.value > $1.value }
                .prefix(2)
                .map { "\($0.key) \($0.value.formatted())" }
            return top.joined(separator: " · ")
        }
    }
}

/// "Flag decision" for one feature or one sample: records a user flag
/// (§6.1). Wrong block / wrong allow count against the feature; Helpful counts
/// for it (what S3 / Q1 need to become eligible).
private struct FlagMenu: View {
    @Bindable var vm: AgentHooksScreenVM
    let feature: String
    var agent: String?
    /// Flag that exact sample; the server fills agent and mode from it.
    var sampleId: AnyCodable?

    @Environment(AppServices.self) private var services

    private static let agents: [(id: String, name: String)] = [
        ("claude_code", "Claude Code"),
        ("codex", "Codex"),
    ]

    private static let kinds: [(id: String, label: String)] = [
        ("wrong_block", String(localized: "agent_hooks.flag.wrong_block", defaultValue: "Wrong block")),
        ("wrong_allow", String(localized: "agent_hooks.flag.wrong_allow", defaultValue: "Wrong allow")),
        ("helpful", String(localized: "agent_hooks.flag.helpful", defaultValue: "Helpful")),
    ]

    var body: some View {
        Menu {
            if sampleId != nil || agent != nil {
                kindButtons(agent: agent)
            } else {
                ForEach(Self.agents, id: \.id) { agent in
                    Section(agent.name) {
                        kindButtons(agent: agent.id)
                    }
                }
            }
        } label: {
            Image(systemName: "flag")
        }
        .menuStyle(.borderlessButton)
        .menuIndicator(.hidden)
        .fixedSize()
        .help(String(localized: "agent_hooks.flag.help", defaultValue: "Flag decision"))
    }

    @ViewBuilder
    private func kindButtons(agent: String?) -> some View {
        ForEach(Self.kinds, id: \.id) { kind in
            Button(kind.label) {
                Task {
                    await vm.flag(client: services.client, feature: feature, kind: kind.id,
                                  agent: agent, sampleId: sampleId)
                }
            }
        }
    }

    static func label(of kind: String) -> String {
        kinds.first { $0.id == kind }?.label ?? kind
    }
}

// MARK: - Benefit

/// §6.3: turn saved tokens into money, context room and prefill time. The
/// server does the math; the assumptions here go out as query parameters.
private struct BenefitSection: View {
    @Bindable var vm: AgentHooksScreenVM
    @Environment(AppServices.self) private var services
    @Environment(\.wardexTheme) private var theme

    var body: some View {
        if let benefit = vm.stats?.benefit {
            SectionHeader(
                String(localized: "agent_hooks.section.benefit", defaultValue: "Benefit"),
                subtitle: String(localized: "agent_hooks.section.benefit.subtitle",
                                 defaultValue: "A saved token is sent again on every later turn, mostly at the cache-read price. Estimates for the period above.")
            ) {
                Button(String(localized: "agent_hooks.benefit.reset", defaultValue: "Reset")) {
                    vm.resetAssumptions(client: services.client)
                }
                .buttonStyle(.wardex(.normal, size: .small))
                .disabled(vm.assumptions == .defaults)
            }
            ListGroup {
                FreeRow {
                    HStack(alignment: .top, spacing: 24) {
                        tile(String(localized: "agent_hooks.benefit.usd", defaultValue: "Cloud cost saved"),
                             value: benefit.usdSaved.map(usd) ?? "–",
                             potential: benefit.potential?.usdSaved.map(usd))
                        tile(String(localized: "agent_hooks.benefit.context", defaultValue: "Context kept free"),
                             value: benefit.contextTokensSaved.map(tokens) ?? "–",
                             potential: benefit.potential?.contextTokensSaved.map(tokens))
                        tile(String(localized: "agent_hooks.benefit.resent", defaultValue: "Re-sent tokens avoided"),
                             value: benefit.resentTokensAvoided.map(tokens) ?? "–",
                             potential: benefit.potential?.resentTokensAvoided.map(tokens))
                        tile(String(localized: "agent_hooks.benefit.prefill", defaultValue: "Local prefill saved"),
                             value: benefit.prefillSecondsSaved.map(duration) ?? "–",
                             potential: benefit.potential?.prefillSecondsSaved.map(duration))
                        Spacer(minLength: 0)
                    }
                }
                Row(label: String(localized: "agent_hooks.benefit.turns", defaultValue: "Turns left in a session"),
                    sublabel: String(localized: "agent_hooks.benefit.turns.sub",
                                     defaultValue: "How many more times a saved tool result would have been re-sent.")) {
                    NumberField(value: vm.assumptionBinding(client: services.client, \.turnsRemaining),
                                suffix: "turns", fractionDigits: 0)
                }
                Row(label: String(localized: "agent_hooks.benefit.cache_write", defaultValue: "Cache write price"),
                    sublabel: String(localized: "agent_hooks.benefit.cache_write.sub",
                                     defaultValue: "Paid once when the result enters the prompt cache.")) {
                    NumberField(value: vm.assumptionBinding(client: services.client, \.cacheWriteUsdPerMtok),
                                suffix: "USD / Mtok", fractionDigits: 2)
                }
                Row(label: String(localized: "agent_hooks.benefit.cache_read", defaultValue: "Cache read price"),
                    sublabel: String(localized: "agent_hooks.benefit.cache_read.sub",
                                     defaultValue: "Paid on every later turn that re-sends it.")) {
                    NumberField(value: vm.assumptionBinding(client: services.client, \.cacheReadUsdPerMtok),
                                suffix: "USD / Mtok", fractionDigits: 2)
                }
                Row(label: String(localized: "agent_hooks.benefit.prefill_speed", defaultValue: "Local prefill speed"),
                    sublabel: String(localized: "agent_hooks.benefit.prefill_speed.sub",
                                     defaultValue: "For agents running on a local model through Wardex."),
                    isLast: true) {
                    NumberField(value: vm.assumptionBinding(client: services.client, \.prefillTokPerS),
                                suffix: "tok/s", fractionDigits: 0)
                }
            }
        }
    }

    /// Realised (features On) on top, potential (Shadow / holdout) below.
    private func tile(_ title: String, value: String, potential: String?) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            Text(title)
                .font(.wardexText(DesignTokens.FontSize.caption, weight: .semibold))
                .foregroundStyle(theme.textTertiary)
                .textCase(.uppercase)
            Text(value)
                .font(.wardexMono(DesignTokens.FontSize.body))
                .monospacedDigit()
                .foregroundStyle(theme.text)
                .help(String(localized: "agent_hooks.benefit.realised.help",
                             defaultValue: "Saved by features set to On."))
            if let potential {
                Text(String(localized: "agent_hooks.benefit.potential",
                            defaultValue: "\(potential) would save if on"))
                    .font(.wardexText(DesignTokens.FontSize.caption))
                    .foregroundStyle(theme.textSecondary)
                    .help(String(localized: "agent_hooks.benefit.potential.help",
                                 defaultValue: "What Shadow and holdout decisions would have saved."))
            }
        }
    }

    private func usd(_ value: Double) -> String { String(format: "$%.2f", value) }

    private func tokens(_ value: Double) -> String { Int(value).formatted() + " tok" }

    private func duration(_ seconds: Double) -> String {
        if seconds < 60 { return String(format: "%.1f s", seconds) }
        if seconds < 3600 { return String(format: "%.1f min", seconds / 60) }
        return String(format: "%.1f h", seconds / 3600)
    }
}

// MARK: - Samples

/// Recent redacted decisions, recorded only while Store samples is on.
private struct SamplesSection: View {
    @Bindable var vm: AgentHooksScreenVM
    @Environment(AppServices.self) private var services
    @Environment(\.wardexTheme) private var theme

    var body: some View {
        SectionHeader(
            String(localized: "agent_hooks.section.samples", defaultValue: "Samples"),
            subtitle: String(localized: "agent_hooks.section.samples.subtitle",
                             defaultValue: "Recent decisions, newest first. Flag the wrong ones so Effect counts them.")
        ) {
            Picker("", selection: Binding(
                get: { vm.samplesFeature ?? "" },
                set: { value in
                    vm.samplesFeature = value.isEmpty ? nil : value
                    Task { await vm.refreshSamples(client: services.client) }
                }
            )) {
                Text(String(localized: "agent_hooks.samples.all", defaultValue: "All features")).tag("")
                ForEach(vm.knownFeatures) { info in
                    Text("\(info.code)  \(info.title)").tag(info.id)
                }
            }
            .pickerStyle(.menu)
            .labelsHidden()
            .fixedSize()
        }
        ListGroup {
            if vm.samples.isEmpty {
                FreeRow(isLast: true) {
                    Text(String(localized: "agent_hooks.samples.empty",
                                defaultValue: "No samples yet. They appear as features act during a session."))
                        .font(.wardexText(DesignTokens.FontSize.subheadline))
                        .foregroundStyle(theme.textSecondary)
                }
            } else {
                ForEach(Array(vm.samples.enumerated()), id: \.offset) { index, sample in
                    FreeRow(isLast: index == vm.samples.count - 1) {
                        HStack(alignment: .firstTextBaseline, spacing: 10) {
                            Text(time(sample.ts))
                                .font(.wardexMono(DesignTokens.FontSize.caption))
                                .foregroundStyle(theme.textTertiary)
                                .frame(width: 64, alignment: .leading)
                            Text(code(sample.feature))
                                .font(.wardexText(DesignTokens.FontSize.callout, weight: .medium))
                                .frame(width: 28, alignment: .leading)
                            Text([sample.decision, sample.mode].compactMap { $0 }.joined(separator: " · "))
                                .font(.wardexText(DesignTokens.FontSize.subheadline))
                                .foregroundStyle(theme.textSecondary)
                                .frame(width: 110, alignment: .leading)
                            Text(summary(sample))
                                .font(.wardexMono(DesignTokens.FontSize.caption))
                                .lineLimit(2)
                                .truncationMode(.tail)
                                .textSelection(.enabled)
                            Spacer(minLength: 8)
                            if let flag = sample.flag {
                                StatusPill(status: .custom(
                                    color: flag == "helpful" ? theme.greenDot : theme.amberDot,
                                    label: FlagMenu.label(of: flag),
                                    fillBg: true
                                ))
                            }
                            if let feature = sample.feature {
                                FlagMenu(vm: vm, feature: feature, agent: sample.agent, sampleId: sample.id)
                            }
                        }
                    }
                }
            }
        }
    }

    private func code(_ feature: String?) -> String {
        AgentHookFeatureInfo.all.first { $0.id == feature }?.code ?? (feature ?? "–")
    }

    private func time(_ ts: Double?) -> String {
        guard let ts else { return "" }
        let date = Date(timeIntervalSince1970: ts)
        return Calendar.current.isDateInToday(date)
            ? date.formatted(date: .omitted, time: .shortened)
            : date.formatted(.dateTime.month(.abbreviated).day())
    }

    private func summary(_ sample: AgentHookSample) -> String {
        var parts: [String] = []
        if let before = sample.tokensBefore, let after = sample.tokensAfter, before > 0 {
            parts.append("\(before.formatted()) → \(after.formatted()) tok")
        }
        for (key, value) in (sample.sample ?? [:]).sorted(by: { $0.key < $1.key }) {
            parts.append("\(key)=\(Self.describe(value))")
        }
        return parts.joined(separator: "  ")
    }

    private static func describe(_ value: AnyCodable) -> String {
        switch value.value {
        case let v as String: v
        case let v as Bool: v ? "true" : "false"
        case let v as Int: String(v)
        case let v as Double: String(format: "%g", v)
        case let v as [AnyCodable]: "[" + v.map(describe).joined(separator: ", ") + "]"
        case is [String: AnyCodable]: "{…}"
        default: "null"
        }
    }
}

// MARK: - Tuning

private struct TuningSection: View {
    @Bindable var vm: AgentHooksScreenVM
    @Environment(AppServices.self) private var services

    var body: some View {
        SectionHeader(
            String(localized: "agent_hooks.section.tuning", defaultValue: "Tuning"),
            subtitle: String(localized: "agent_hooks.section.tuning.subtitle",
                             defaultValue: "Thresholds for each feature. Click Apply to save.")
        )
        ListGroup {
            Row(label: String(localized: "agent_hooks.tune.compress_threshold", defaultValue: "Compress output above"),
                sublabel: String(localized: "agent_hooks.tune.compress_threshold.sub",
                                 defaultValue: "T2 leaves shorter output untouched.")) {
                NumberField(value: vm.intBinding("output_compress", \.thresholdTokens), suffix: "tokens")
            }
            Row(label: String(localized: "agent_hooks.tune.keep_lines", defaultValue: "Keep first / last lines")) {
                HStack(spacing: 6) {
                    NumberField(value: vm.intBinding("output_compress", \.keepHeadLines), suffix: nil, width: 70)
                    Text("/")
                    NumberField(value: vm.intBinding("output_compress", \.keepTailLines), suffix: "lines", width: 70)
                }
            }
            Row(label: String(localized: "agent_hooks.tune.path_min", defaultValue: "Guard generated files above"),
                sublabel: String(localized: "agent_hooks.tune.path_min.sub",
                                 defaultValue: "T4 lets small lockfiles through so the model can check a version.")) {
                NumberField(value: vm.intBinding("read_guard", \.pathRuleMinTokens), suffix: "tokens")
            }
            Row(label: String(localized: "agent_hooks.tune.large_read", defaultValue: "Whole-file reads above"),
                sublabel: String(localized: "agent_hooks.tune.large_read.sub",
                                 defaultValue: "Only for reads that bypass Claude Code's 25,000-token cap (allow_large).")) {
                HStack(spacing: 8) {
                    NumberField(value: vm.intBinding("read_guard", \.maxReadTokens), suffix: "tokens")
                    Segmented(
                        selection: Binding(
                            get: { vm.draft?.features["read_guard"]?.action ?? "deny" },
                            set: { value in vm.update(client: services.client) { $0.features["read_guard"]?.action = value } }
                        ),
                        options: [
                            ("deny", String(localized: "agent_hooks.tune.deny", defaultValue: "Stop")),
                            ("add_limit", String(localized: "agent_hooks.tune.add_limit", defaultValue: "Limit")),
                        ]
                    )
                    .frame(width: 120)
                }
            }
            Row(label: String(localized: "agent_hooks.tune.switch_min", defaultValue: "Model-switch guard from"),
                sublabel: String(localized: "agent_hooks.tune.switch_min.sub",
                                 defaultValue: "C1 stays quiet for smaller conversations.")) {
                HStack(spacing: 8) {
                    NumberField(value: vm.intBinding("model_switch_guard", \.minContextTokens), suffix: "tokens")
                    Segmented(
                        selection: Binding(
                            get: { vm.draft?.features["model_switch_guard"]?.action ?? "confirm" },
                            set: { value in vm.update(client: services.client) { $0.features["model_switch_guard"]?.action = value } }
                        ),
                        options: [
                            ("confirm", String(localized: "agent_hooks.tune.confirm", defaultValue: "Ask")),
                            ("warn", String(localized: "agent_hooks.tune.warn", defaultValue: "Warn")),
                        ]
                    )
                    .frame(width: 120)
                }
            }
            Row(label: String(localized: "agent_hooks.tune.resume_min", defaultValue: "Cold-resume notice from"),
                sublabel: String(localized: "agent_hooks.tune.resume_min.sub",
                                 defaultValue: "C2 only speaks up above this re-cache cost."),
                isLast: extraRows.isEmpty) {
                NumberField(value: vm.doubleBinding("resume_cache_notice", \.minUsd), suffix: "USD", fractionDigits: 2)
            }
            ForEach(Array(extraRows.enumerated()), id: \.element) { index, feature in
                extraRow(feature, isLast: index == extraRows.count - 1)
            }
        }
    }

    /// Knobs of the newer features, shown only when the server has them.
    private var extraRows: [String] {
        ["test_summary", "mcp_trim", "generated_guard", "rule_check", "diff_review"]
            .filter { vm.draft?.features[$0] != nil }
    }

    @ViewBuilder
    private func extraRow(_ feature: String, isLast: Bool) -> some View {
        switch feature {
        case "test_summary":
            Row(label: String(localized: "agent_hooks.tune.test_threshold", defaultValue: "Summarize test logs above"),
                sublabel: String(localized: "agent_hooks.tune.test_threshold.sub",
                                 defaultValue: "T3 leaves shorter test output untouched."),
                isLast: isLast) {
                NumberField(value: vm.intBinding("test_summary", \.thresholdTokens), suffix: "tokens")
            }
        case "mcp_trim":
            Row(label: String(localized: "agent_hooks.tune.mcp_threshold", defaultValue: "Trim MCP results above"),
                sublabel: String(localized: "agent_hooks.tune.mcp_threshold.sub",
                                 defaultValue: "T5 passes smaller MCP and WebFetch results through."),
                isLast: isLast) {
                NumberField(value: vm.intBinding("mcp_trim", \.thresholdTokens), suffix: "tokens")
            }
        case "generated_guard":
            Row(label: String(localized: "agent_hooks.tune.generated_action", defaultValue: "Edits to generated files"),
                sublabel: String(localized: "agent_hooks.tune.generated_action.sub",
                                 defaultValue: "S4 asks first, or stops the edit and points to the source file."),
                isLast: isLast) {
                Segmented(
                    selection: Binding(
                        get: { vm.draft?.features["generated_guard"]?.action ?? "ask" },
                        set: { value in vm.update(client: services.client) { $0.features["generated_guard"]?.action = value } }
                    ),
                    options: [
                        ("ask", String(localized: "agent_hooks.tune.confirm", defaultValue: "Ask")),
                        ("deny", String(localized: "agent_hooks.tune.deny", defaultValue: "Stop")),
                    ]
                )
                .frame(width: 120)
            }
        case "rule_check":
            Row(label: String(localized: "agent_hooks.tune.rule_timeout", defaultValue: "Rule check time limit"),
                sublabel: String(localized: "agent_hooks.tune.rule_timeout.sub",
                                 defaultValue: "S3 gives up and lets the edit through after this."),
                isLast: isLast) {
                NumberField(value: vm.intBinding("rule_check", \.timeoutMs), suffix: "ms")
            }
            .disabled(!vm.llmEnabled)
        case "diff_review":
            Row(label: String(localized: "agent_hooks.tune.review_limits", defaultValue: "Diff review"),
                sublabel: String(localized: "agent_hooks.tune.review_limits.sub",
                                 defaultValue: "Q1 skips edits under this many changed lines and gives up after the time limit."),
                isLast: isLast) {
                HStack(spacing: 8) {
                    NumberField(value: vm.intBinding("diff_review", \.minChangedLines), suffix: "lines", width: 70)
                    NumberField(value: vm.intBinding("diff_review", \.timeoutMs), suffix: "ms", width: 80)
                }
            }
            .disabled(!vm.llmEnabled)
        default:
            EmptyView()
        }
    }
}

/// Compact numeric field with an optional unit suffix.
private struct NumberField: View {
    let value: Binding<Double>
    let suffix: String?
    let width: CGFloat
    let fractionDigits: Int

    @Environment(\.wardexTheme) private var theme

    init(value: Binding<Int>, suffix: String?, width: CGFloat = 90) {
        self.value = Binding(
            get: { Double(value.wrappedValue) },
            set: { value.wrappedValue = Int($0.rounded()) }
        )
        self.suffix = suffix
        self.width = width
        self.fractionDigits = 0
    }

    init(value: Binding<Double>, suffix: String?, width: CGFloat = 90, fractionDigits: Int = 2) {
        self.value = value
        self.suffix = suffix
        self.width = width
        self.fractionDigits = fractionDigits
    }

    var body: some View {
        HStack(spacing: 5) {
            TextField("", value: value, format: .number.precision(.fractionLength(fractionDigits)))
                .textFieldStyle(.roundedBorder)
                .multilineTextAlignment(.trailing)
                .font(.wardexMono(DesignTokens.FontSize.callout))
                .frame(width: width)
            if let suffix {
                Text(suffix)
                    .font(.wardexText(DesignTokens.FontSize.subheadline))
                    .foregroundStyle(theme.textSecondary)
            }
        }
    }
}

// MARK: - Projects

/// Read-only list of project rule files (CLAUDE.md / AGENTS.md) and their
/// trust state. Trusting happens in the CLI so a tool call cannot do it.
private struct ProjectFilesGroup: View {
    let files: [AgentHookProjectFile]

    @Environment(\.wardexTheme) private var theme

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(String(localized: "agent_hooks.project_files.title", defaultValue: "Rule files"))
                .font(.wardexText(DesignTokens.FontSize.caption, weight: .semibold))
                .foregroundStyle(theme.textTertiary)
                .textCase(.uppercase)
            Text(String(localized: "agent_hooks.project_files.hint",
                        defaultValue: "S3 only reads trusted files. Trust one with `wardex hooks trust <path>`; an edited file needs trusting again."))
                .font(.wardexText(DesignTokens.FontSize.caption))
                .foregroundStyle(theme.textTertiary)
                .textSelection(.enabled)
        }
        .padding(.horizontal, 28)
        .padding(.top, 6)
        .padding(.bottom, 4)
        ListGroup {
            if files.isEmpty {
                FreeRow(isLast: true) {
                    Text(String(localized: "agent_hooks.project_files.empty",
                                defaultValue: "No rule files trusted yet."))
                        .font(.wardexText(DesignTokens.FontSize.subheadline))
                        .foregroundStyle(theme.textSecondary)
                }
            } else {
                ForEach(Array(files.enumerated()), id: \.element.id) { index, file in
                    FreeRow(isLast: index == files.count - 1) {
                        HStack(spacing: 8) {
                            Image(systemName: "doc.text")
                                .foregroundStyle(theme.textSecondary)
                            Text(file.path)
                                .font(.wardexMono(DesignTokens.FontSize.callout))
                                .lineLimit(1)
                                .truncationMode(.middle)
                                .textSelection(.enabled)
                                .help(file.sha256.map { "sha256 \($0)" } ?? "")
                            Spacer(minLength: 8)
                            StatusPill(status: .custom(
                                color: color(file.state),
                                label: label(file.state),
                                fillBg: true
                            ))
                        }
                    }
                }
            }
        }
    }

    private func color(_ state: String) -> Color {
        switch state {
        case "trusted": theme.greenDot
        case "modified": theme.amberDot
        case "missing": theme.redDot
        default: theme.textTertiary
        }
    }

    private func label(_ state: String) -> String {
        switch state {
        case "trusted": String(localized: "agent_hooks.project_files.trusted", defaultValue: "Trusted")
        case "modified": String(localized: "agent_hooks.project_files.modified", defaultValue: "Modified")
        case "missing": String(localized: "agent_hooks.project_files.missing", defaultValue: "Missing")
        default: state
        }
    }
}

private struct ProjectsSection: View {
    @Bindable var vm: AgentHooksScreenVM
    @Environment(AppServices.self) private var services
    @Environment(\.wardexTheme) private var theme

    var body: some View {
        SectionHeader(
            String(localized: "agent_hooks.section.projects", defaultValue: "Projects"),
            subtitle: String(localized: "agent_hooks.section.projects.subtitle",
                             defaultValue: "Override feature modes for a folder and everything under it, matched on the agent's working directory.")
        ) {
            Button(String(localized: "agent_hooks.projects.add", defaultValue: "Add Folder…")) {
                pickFolder()
            }
            .buttonStyle(.wardex(.normal, size: .small))
        }
        ListGroup {
            let projects = vm.draft?.projects ?? []
            if projects.isEmpty {
                FreeRow(isLast: true) {
                    Text(String(localized: "agent_hooks.projects.empty",
                                defaultValue: "No overrides. Every folder uses the modes above."))
                        .font(.wardexText(DesignTokens.FontSize.subheadline))
                        .foregroundStyle(theme.textSecondary)
                }
            } else {
                ForEach(Array(projects.enumerated()), id: \.element.id) { index, project in
                    FreeRow(isLast: index == projects.count - 1) {
                        VStack(alignment: .leading, spacing: 8) {
                            HStack(spacing: 8) {
                                Image(systemName: "folder")
                                    .foregroundStyle(theme.textSecondary)
                                Text(project.path)
                                    .font(.wardexMono(DesignTokens.FontSize.callout))
                                    .lineLimit(1)
                                    .truncationMode(.middle)
                                Spacer(minLength: 8)
                                Button {
                                    vm.removeProject(client: services.client, path: project.path)
                                } label: {
                                    Image(systemName: "trash")
                                }
                                .buttonStyle(.wardex(.plain, size: .small))
                                .help(String(localized: "agent_hooks.projects.remove", defaultValue: "Remove override"))
                            }
                            LazyVGrid(columns: [GridItem(.adaptive(minimum: 120), spacing: 12, alignment: .leading)],
                                      alignment: .leading, spacing: 6) {
                                ForEach(vm.knownFeatures) { info in
                                    Picker(info.code, selection: Binding(
                                        get: { vm.projectMode(path: project.path, feature: info.id) },
                                        set: { vm.setProjectMode(client: services.client, path: project.path,
                                                                 feature: info.id, mode: $0) }
                                    )) {
                                        Text(String(localized: "agent_hooks.mode.inherit", defaultValue: "Inherit"))
                                            .tag("inherit")
                                        ForEach(modeOptions, id: \.value) { option in
                                            Text(option.label).tag(option.value)
                                        }
                                    }
                                    .pickerStyle(.menu)
                                    .fixedSize()
                                    .help(info.title)
                                }
                            }
                        }
                    }
                }
            }
        }
        if let files = vm.projectFiles {
            ProjectFilesGroup(files: files)
        }
    }

    private func pickFolder() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        panel.prompt = String(localized: "agent_hooks.projects.choose", defaultValue: "Choose")
        if panel.runModal() == .OK, let url = panel.url {
            vm.addProject(client: services.client, path: url.path)
        }
    }
}
