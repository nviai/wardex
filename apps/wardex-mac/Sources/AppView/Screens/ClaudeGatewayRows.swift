// Claude Code route rows inside Integrations → Claude Code: Local / Claude /
// Auto, the user's own Claude login, subscription quota, and the fallback
// chain used when the quota runs out. Backed by /admin/api/gateway.
//
// Wardex never handles the Claude login itself: "Log in…" opens Terminal with
// `claude auth login`, and the status comes from `claude auth status`.
//
// The optional Anthropic API key (pay per token) is the one credential the
// server keeps: it is sent once to PUT /admin/api/gateway and never read
// back; the app only sees whether one is set and its last four characters.

import AppKit
import SwiftUI

@MainActor
@Observable
final class ClaudeGatewayVM {
    private(set) var status: GatewayStatusDTO?
    var fallbackText: String = ""
    /// A key being typed; cleared as soon as it is sent.
    var apiKeyText: String = ""
    var tokenCapText: String = ""
    var lastError: String?
    private(set) var isSaving = false

    var mode: String { status?.config.mode ?? "claude" }

    func load(client: WardexClient, refreshLogin: Bool = false) async {
        do {
            let fresh = try await client.getGateway(refreshLogin: refreshLogin)
            if status == nil || status?.config.fallbackChain != fresh.config.fallbackChain {
                fallbackText = fresh.config.fallbackChain.joined(separator: ", ")
            }
            if status == nil || status?.config.apiKeyDailyTokenLimit != fresh.config.apiKeyDailyTokenLimit {
                tokenCapText = Self.capText(fresh.config.apiKeyDailyTokenLimit)
            }
            status = fresh
            lastError = nil
        } catch {
            lastError = error.wardexDescription
        }
    }

    func apply(client: WardexClient, _ patch: GatewayPatch) async {
        isSaving = true
        defer { isSaving = false }
        do {
            status = try await client.updateGateway(patch)
            lastError = nil
        } catch {
            lastError = error.wardexDescription
        }
    }

    func commitFallback(client: WardexClient) async {
        let chain = fallbackText
            .split(separator: ",")
            .map { $0.trimmingCharacters(in: .whitespaces) }
            .filter { !$0.isEmpty }
        guard chain != status?.config.fallbackChain else { return }
        await apply(client: client, GatewayPatch(fallbackChain: chain))
    }

    func commitApiKey(client: WardexClient) async {
        let key = apiKeyText.trimmingCharacters(in: .whitespacesAndNewlines)
        apiKeyText = ""
        guard !key.isEmpty else { return }
        await apply(client: client, GatewayPatch(anthropicApiKey: key))
    }

    func removeApiKey(client: WardexClient) async {
        await apply(client: client, GatewayPatch(anthropicApiKey: ""))
    }

    func commitTokenCap(client: WardexClient) async {
        let digits = tokenCapText.filter(\.isNumber)
        let cap = Int(digits) ?? 0
        tokenCapText = Self.capText(cap)
        guard cap != (status?.config.apiKeyDailyTokenLimit ?? 0) else { return }
        await apply(client: client, GatewayPatch(apiKeyDailyTokenLimit: cap))
    }

    static func capText(_ cap: Int?) -> String {
        guard let cap, cap > 0 else { return "" }
        return String(cap)
    }

    /// Opens Terminal with `claude auth login`; no Automation permission needed.
    func openLogin() {
        let url = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".wardex/claude-login.command")
        let script = """
        #!/bin/zsh -l
        echo "Sign in to Claude Code. Wardex never sees your credentials."
        claude auth login
        echo; echo "Done. You can close this window and return to Wardex."
        """
        do {
            try FileManager.default.createDirectory(
                at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
            try script.write(to: url, atomically: true, encoding: .utf8)
            try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: url.path)
            NSWorkspace.shared.open(url)
        } catch {
            lastError = error.localizedDescription
        }
    }
}

struct ClaudeRouteRows: View {
    @Bindable var gw: ClaudeGatewayVM
    @Bindable var vm: IntegrationsScreenVM
    let client: WardexClient

    @Environment(\.wardexTheme) private var theme

    var body: some View {
        Row(label: String(localized: "integrations.claude.route", defaultValue: "Route"),
            sublabel: routeSublabel) {
            Segmented(
                selection: Binding(
                    get: { gw.mode },
                    set: { mode in
                        vm.claudeMode = mode == "local" ? "local" : "cloud"
                        Task { await gw.apply(client: client, GatewayPatch(routeMode: mode)) }
                    }
                ),
                options: [
                    ("local", String(localized: "integrations.claude.route.local", defaultValue: "Local")),
                    ("claude", String(localized: "integrations.claude.route.claude", defaultValue: "Claude")),
                    ("auto", String(localized: "integrations.claude.route.auto", defaultValue: "Auto")),
                ]
            )
            .frame(width: 210)
        }
        if gw.mode != "local" {
            loginRow
            quotaRow
        }
        if gw.mode == "auto" {
            Row(label: String(localized: "integrations.claude.fallback", defaultValue: "Fallback models"),
                sublabel: String(localized: "integrations.claude.fallback.sub",
                                 defaultValue: "Claude models tried, in order, when the requested model's own quota is used up.")) {
                TextField("claude-sonnet-5-5, claude-haiku-5-5", text: $gw.fallbackText)
                    .textFieldStyle(.roundedBorder)
                    .font(.wardexMono(DesignTokens.FontSize.callout))
                    .frame(width: .controlWide)
                    .onSubmit { Task { await gw.commitFallback(client: client) } }
            }
            apiKeyRows
            Row(label: String(localized: "integrations.claude.local_model", defaultValue: "Local fallback model"),
                sublabel: String(localized: "integrations.claude.local_model.sub",
                                 defaultValue: "Serves requests when the whole Claude quota (5h or 7d) is used up, until it resets."),
                warning: gw.status?.config.localModel == nil
                    ? String(localized: "integrations.claude.local_model.missing",
                             defaultValue: "No local model: Auto can only use Claude.")
                    : nil) {
                Popup(
                    selection: Binding(
                        get: { gw.status?.config.localModel ?? "" },
                        set: { model in
                            Task { await gw.apply(client: client, GatewayPatch(localModel: model)) }
                        }
                    ),
                    width: .controlMedium,
                    options: vm.modelOptions
                )
            }
            Row(label: String(localized: "integrations.claude.small_local", defaultValue: "Haiku requests run locally"),
                sublabel: String(localized: "integrations.claude.small_local.sub",
                                 defaultValue: "Saves quota on quick tasks and subagents that ask for Haiku. Uses the Haiku model below, or the fallback model.")) {
                RowSwitch(isOn: Binding(
                    get: { gw.status?.config.smallTasksLocal ?? false },
                    set: { on in Task { await gw.apply(client: client, GatewayPatch(smallTasksLocal: on)) } }
                ))
            }
            Row(label: String(localized: "integrations.claude.switch_early", defaultValue: "Switch to local at"),
                sublabel: String(localized: "integrations.claude.switch_early.sub",
                                 defaultValue: "Move before Claude blocks you, so a long answer is not cut off.")) {
                Segmented(
                    selection: Binding(
                        get: { thresholdKey(gw.status?.config.proactiveThreshold ?? 0.95) },
                        set: { key in
                            Task { await gw.apply(client: client, GatewayPatch(proactiveThreshold: Double(key)! / 100)) }
                        }
                    ),
                    options: [("90", "90%"), ("95", "95%"),
                              ("100", String(localized: "integrations.claude.switch_early.block", defaultValue: "Block"))]
                )
                .frame(width: 190)
            }
        }
        if gw.mode != "local" {
            lastRouteRow
        }
        if let error = gw.lastError {
            FreeRow {
                Text(error)
                    .font(.wardexText(DesignTokens.FontSize.subheadline))
                    .foregroundStyle(theme.redDot)
            }
        }
    }

    // MARK: rows

    /// Pay-per-token step between the fallback models and the local model.
    @ViewBuilder
    private var apiKeyRows: some View {
        let config = gw.status?.config
        let key = config?.apiKey
        let on = config?.apiKeyFallback ?? false
        Row(label: String(localized: "integrations.claude.api_key_fallback", defaultValue: "Anthropic API key fallback"),
            sublabel: String(localized: "integrations.claude.api_key_fallback.sub",
                             defaultValue: "Pay per token: when the plan's quota is used up, retry on the Anthropic API with your Console key before the local model."),
            warning: on && key?.configured != true
                ? String(localized: "integrations.claude.api_key_fallback.missing",
                         defaultValue: "No API key: this step is skipped.")
                : nil) {
            RowSwitch(isOn: Binding(
                get: { on },
                set: { value in Task { await gw.apply(client: client, GatewayPatch(apiKeyFallback: value)) } }
            ))
        }
        if on || key?.configured == true {
            Row(label: String(localized: "integrations.claude.api_key", defaultValue: "API key"),
                sublabel: apiKeySublabel(key)) {
                HStack(spacing: 8) {
                    if key?.configured == true {
                        Text("…" + (key?.last4 ?? "••••"))
                            .font(.wardexMono(DesignTokens.FontSize.callout))
                            .foregroundStyle(theme.textSecondary)
                        if key?.source != "env" {
                            Button(String(localized: "integrations.claude.api_key.remove", defaultValue: "Remove")) {
                                Task { await gw.removeApiKey(client: client) }
                            }
                            .buttonStyle(.wardex(.normal, size: .small))
                        }
                    }
                    if key?.source != "env" {
                        SecureField(String(localized: "integrations.claude.api_key.placeholder",
                                           defaultValue: "sk-ant-api…"),
                                    text: $gw.apiKeyText)
                            .textFieldStyle(.roundedBorder)
                            .font(.wardexMono(DesignTokens.FontSize.callout))
                            .frame(width: .controlMedium)
                            .onSubmit { Task { await gw.commitApiKey(client: client) } }
                    }
                }
            }
            Row(label: String(localized: "integrations.claude.api_key_cap", defaultValue: "Daily token cap"),
                sublabel: String(localized: "integrations.claude.api_key_cap.sub",
                                 defaultValue: "Input, cache-write and output tokens billed on the key per day; after that, the local model. Empty = no cap.")) {
                TextField(String(localized: "integrations.claude.api_key_cap.none", defaultValue: "No cap"),
                          text: $gw.tokenCapText)
                    .textFieldStyle(.roundedBorder)
                    .font(.wardexMono(DesignTokens.FontSize.callout))
                    .multilineTextAlignment(.trailing)
                    .frame(width: 120)
                    .onSubmit { Task { await gw.commitTokenCap(client: client) } }
            }
            Row(label: String(localized: "integrations.claude.api_key_usage", defaultValue: "Billed on the key today"),
                sublabel: apiKeyCapSublabel) {
                Text(apiKeyUsageText)
                    .font(.wardexMono(DesignTokens.FontSize.subheadline))
                    .foregroundStyle(theme.textSecondary)
            }
        }
    }

    private func apiKeySublabel(_ key: GatewayApiKeyDTO?) -> String {
        if key?.source == "env" {
            return String(localized: "integrations.claude.api_key.env",
                          defaultValue: "From WARDEX_ANTHROPIC_API_KEY in the server's environment.")
        }
        return String(localized: "integrations.claude.api_key.sub",
                      defaultValue: "A Console key (console.anthropic.com), not your Claude login. Stored in Wardex's settings.json (owner-only) and never shown again.")
    }

    private var apiKeyUsageText: String {
        guard let today = gw.status?.apiKeyUsage?.today, today.requests > 0 else {
            return String(localized: "integrations.claude.api_key_usage.none", defaultValue: "Nothing yet")
        }
        let input = today.inputTokens + today.cacheCreationInputTokens
        return "\(today.requests) req · \(input.formatted()) in · \(today.outputTokens.formatted()) out"
    }

    private var apiKeyCapSublabel: String? {
        guard let usage = gw.status?.apiKeyUsage else { return nil }
        var parts: [String] = []
        if usage.today.cacheReadInputTokens > 0 {
            parts.append("\(usage.today.cacheReadInputTokens.formatted()) cache-read tokens")
        }
        if let limit = usage.dailyTokenLimit {
            parts.append("\(usage.cappedTokensToday.formatted()) of \(limit.formatted()) cap")
        }
        return parts.isEmpty ? nil : parts.joined(separator: " · ")
    }

    private var loginRow: some View {
        let login = gw.status?.claudeLogin
        let signedIn = login?.loggedIn == true
        return Row(label: String(localized: "integrations.claude.login", defaultValue: "Claude account"),
                   sublabel: loginSublabel(login)) {
            HStack(spacing: 8) {
                StatusPill(status: .custom(
                    color: signedIn ? theme.greenDot : theme.amberDot,
                    label: signedIn
                        ? String(localized: "integrations.claude.login.on", defaultValue: "Signed in")
                        : String(localized: "integrations.claude.login.off", defaultValue: "Not signed in"),
                    fillBg: true
                ))
                if login?.installed != false {
                    Button(signedIn
                           ? String(localized: "integrations.claude.login.switch", defaultValue: "Switch Account…")
                           : String(localized: "integrations.claude.login.button", defaultValue: "Log In…")) {
                        gw.openLogin()
                    }
                    .buttonStyle(.wardex(.normal, size: .small))
                }
                Button {
                    Task { await gw.load(client: client, refreshLogin: true) }
                } label: {
                    Image(systemName: "arrow.clockwise")
                }
                .buttonStyle(.wardex(.plain, size: .small))
                .help(String(localized: "integrations.claude.login.refresh", defaultValue: "Check again"))
            }
        }
    }

    private var quotaRow: some View {
        let buckets = gw.status?.quota.buckets ?? [:]
        return Row(label: String(localized: "integrations.claude.quota", defaultValue: "Claude quota"),
                   sublabel: quotaSublabel) {
            VStack(alignment: .trailing, spacing: 5) {
                quotaBar("5h", buckets["5h"])
                quotaBar("7d", buckets["7d"])
            }
        }
    }

    private func quotaBar(_ name: String, _ bucket: QuotaBucketDTO?) -> some View {
        let value = bucket?.utilization
        let color = (value ?? 0) >= 0.95 ? theme.redDot : (value ?? 0) >= 0.8 ? theme.amberDot : theme.greenDot
        return HStack(spacing: 8) {
            Text(name)
                .font(.wardexMono(DesignTokens.FontSize.subheadline))
                .foregroundStyle(theme.textSecondary)
            ProgressBar(progress: value ?? 0, tint: color)
                .frame(width: 120)
            Text(value.map { "\(Int(($0 * 100).rounded()))%" } ?? "–")
                .font(.wardexMono(DesignTokens.FontSize.subheadline))
                .frame(width: 38, alignment: .trailing)
            Text(bucket?.reset.map { "↻ " + Self.time($0) } ?? "")
                .font(.wardexText(DesignTokens.FontSize.subheadline))
                .foregroundStyle(theme.textTertiary)
                .frame(width: 92, alignment: .leading)
        }
    }

    private var lastRouteRow: some View {
        let last = gw.status?.lastRoute
        let counters = gw.status?.counters ?? [:]
        let summary = ["cloud", "api_key", "local", "fallback"].compactMap { key -> String? in
            // The client decodes with convertFromSnakeCase, which also
            // rewrites dictionary keys: "api_key" arrives as "apiKey".
            guard let n = counters[key] ?? counters[key == "api_key" ? "apiKey" : key], n > 0 else { return nil }
            return "\(key == "api_key" ? "API key" : key) \(n)"
        }.joined(separator: " · ")
        return Row(label: String(localized: "integrations.claude.last_route", defaultValue: "Last request"),
                   sublabel: summary.isEmpty ? nil : summary) {
            if let last {
                HStack(spacing: 6) {
                    StatusPill(status: .custom(
                        color: last.kind == "local" ? theme.blueDot
                            : last.kind == "api_key" ? theme.amberDot : theme.greenDot,
                        label: last.kind == "local" ? "Local"
                            : last.kind == "api_key" ? "API key" : "Claude",
                        fillBg: true
                    ))
                    Text(last.model + (last.detail.isEmpty ? "" : " · \(last.detail)"))
                        .font(.wardexText(DesignTokens.FontSize.subheadline))
                        .foregroundStyle(theme.textSecondary)
                        .lineLimit(1)
                        .truncationMode(.middle)
                        .frame(maxWidth: 300, alignment: .trailing)
                }
            } else {
                Text(String(localized: "integrations.claude.last_route.none",
                            defaultValue: "No requests yet"))
                    .font(.wardexText(DesignTokens.FontSize.subheadline))
                    .foregroundStyle(theme.textTertiary)
            }
        }
        .task(id: gw.mode) {
            while !Task.isCancelled {
                await gw.load(client: client)
                try? await Task.sleep(for: .seconds(5))
            }
        }
    }

    // MARK: text

    private var routeSublabel: String {
        switch gw.mode {
        case "local":
            return String(localized: "integrations.claude.route.local.sub",
                          defaultValue: "Every request runs on a local model.")
        case "auto":
            return String(localized: "integrations.claude.route.auto.sub",
                          defaultValue: "Your Claude plan first. When its quota runs out, the fallback models, then (if on) your API key, then a local model, until it resets.")
        default:
            return String(localized: "integrations.claude.route.claude.sub",
                          defaultValue: "Your Claude plan, through Wardex: quota is tracked, nothing is rerouted.")
        }
    }

    private var quotaSublabel: String? {
        guard let quota = gw.status?.quota else { return nil }
        if let until = quota.accountBlockedUntil {
            return (quota.accountBlockReason ?? "Blocked") + " · until " + Self.time(until)
        }
        if quota.updatedAt == nil {
            return String(localized: "integrations.claude.quota.unknown",
                          defaultValue: "Shown after the first request through Wardex.")
        }
        return nil
    }

    private func loginSublabel(_ login: ClaudeLoginDTO?) -> String {
        guard let login else { return "" }
        if !login.installed {
            return String(localized: "integrations.claude.login.missing",
                          defaultValue: "Claude Code is not installed.")
        }
        if login.loggedIn {
            return String(localized: "integrations.claude.login.method",
                          defaultValue: "Claude Code's own login (\(login.authMethod ?? "claude.ai")). Wardex only forwards it.")
        }
        return String(localized: "integrations.claude.login.hint",
                      defaultValue: "Sign in once with Claude Code; Wardex never stores credentials.")
    }

    private func thresholdKey(_ value: Double) -> String {
        value >= 0.999 ? "100" : value <= 0.9 ? "90" : "95"
    }

    private static func time(_ epoch: Double) -> String {
        let date = Date(timeIntervalSince1970: epoch)
        let formatter = DateFormatter()
        formatter.dateFormat = Calendar.current.isDateInToday(date) ? "HH:mm" : "EEE HH:mm"
        return formatter.string(from: date)
    }
}
