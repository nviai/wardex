// Claude Code route rows inside Integrations → Claude Code: Local / Claude /
// Auto, the user's own Claude login, subscription quota, and the fallback
// chain used when the quota runs out. Backed by /admin/api/gateway.
//
// nMLX never handles the Claude login itself: "Log in…" opens Terminal with
// `claude auth login`, and the status comes from `claude auth status`.

import AppKit
import SwiftUI

@MainActor
@Observable
final class ClaudeGatewayVM {
    private(set) var status: GatewayStatusDTO?
    var fallbackText: String = ""
    var lastError: String?
    private(set) var isSaving = false

    var mode: String { status?.config.mode ?? "claude" }

    func load(client: NMLXClient, refreshLogin: Bool = false) async {
        do {
            let fresh = try await client.getGateway(refreshLogin: refreshLogin)
            if status == nil || status?.config.fallbackChain != fresh.config.fallbackChain {
                fallbackText = fresh.config.fallbackChain.joined(separator: ", ")
            }
            status = fresh
            lastError = nil
        } catch {
            lastError = error.nmlxDescription
        }
    }

    func apply(client: NMLXClient, _ patch: GatewayPatch) async {
        isSaving = true
        defer { isSaving = false }
        do {
            status = try await client.updateGateway(patch)
            lastError = nil
        } catch {
            lastError = error.nmlxDescription
        }
    }

    func commitFallback(client: NMLXClient) async {
        let chain = fallbackText
            .split(separator: ",")
            .map { $0.trimmingCharacters(in: .whitespaces) }
            .filter { !$0.isEmpty }
        guard chain != status?.config.fallbackChain else { return }
        await apply(client: client, GatewayPatch(fallbackChain: chain))
    }

    /// Opens Terminal with `claude auth login`; no Automation permission needed.
    func openLogin() {
        let url = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".nmlx/claude-login.command")
        let script = """
        #!/bin/zsh -l
        echo "Sign in to Claude Code. nMLX never sees your credentials."
        claude auth login
        echo; echo "Done. You can close this window and return to nMLX."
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
    let client: NMLXClient

    @Environment(\.nmlxTheme) private var theme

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
                    .font(.nmlxMono(DesignTokens.FontSize.callout))
                    .frame(width: .controlWide)
                    .onSubmit { Task { await gw.commitFallback(client: client) } }
            }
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
                    .font(.nmlxText(DesignTokens.FontSize.subheadline))
                    .foregroundStyle(theme.redDot)
            }
        }
    }

    // MARK: rows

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
                    .buttonStyle(.nmlx(.normal, size: .small))
                }
                Button {
                    Task { await gw.load(client: client, refreshLogin: true) }
                } label: {
                    Image(systemName: "arrow.clockwise")
                }
                .buttonStyle(.nmlx(.plain, size: .small))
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
                .font(.nmlxMono(DesignTokens.FontSize.subheadline))
                .foregroundStyle(theme.textSecondary)
            ProgressBar(progress: value ?? 0, tint: color)
                .frame(width: 120)
            Text(value.map { "\(Int(($0 * 100).rounded()))%" } ?? "–")
                .font(.nmlxMono(DesignTokens.FontSize.subheadline))
                .frame(width: 38, alignment: .trailing)
            Text(bucket?.reset.map { "↻ " + Self.time($0) } ?? "")
                .font(.nmlxText(DesignTokens.FontSize.subheadline))
                .foregroundStyle(theme.textTertiary)
                .frame(width: 92, alignment: .leading)
        }
    }

    private var lastRouteRow: some View {
        let last = gw.status?.lastRoute
        let counters = gw.status?.counters ?? [:]
        let summary = ["cloud", "local", "fallback"].compactMap { key -> String? in
            guard let n = counters[key], n > 0 else { return nil }
            return "\(key) \(n)"
        }.joined(separator: " · ")
        return Row(label: String(localized: "integrations.claude.last_route", defaultValue: "Last request"),
                   sublabel: summary.isEmpty ? nil : summary) {
            if let last {
                HStack(spacing: 6) {
                    StatusPill(status: .custom(
                        color: last.kind == "local" ? theme.blueDot : theme.greenDot,
                        label: last.kind == "local" ? "Local" : "Claude",
                        fillBg: true
                    ))
                    Text(last.model + (last.detail.isEmpty ? "" : " · \(last.detail)"))
                        .font(.nmlxText(DesignTokens.FontSize.subheadline))
                        .foregroundStyle(theme.textSecondary)
                        .lineLimit(1)
                        .truncationMode(.middle)
                        .frame(maxWidth: 300, alignment: .trailing)
                }
            } else {
                Text(String(localized: "integrations.claude.last_route.none",
                            defaultValue: "No requests yet"))
                    .font(.nmlxText(DesignTokens.FontSize.subheadline))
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
                          defaultValue: "Your Claude plan first. When its quota runs out, the fallback models, then a local model, until it resets.")
        default:
            return String(localized: "integrations.claude.route.claude.sub",
                          defaultValue: "Your Claude plan, through nMLX: quota is tracked, nothing is rerouted.")
        }
    }

    private var quotaSublabel: String? {
        guard let quota = gw.status?.quota else { return nil }
        if let until = quota.accountBlockedUntil {
            return (quota.accountBlockReason ?? "Blocked") + " · until " + Self.time(until)
        }
        if quota.updatedAt == nil {
            return String(localized: "integrations.claude.quota.unknown",
                          defaultValue: "Shown after the first request through nMLX.")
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
                          defaultValue: "Claude Code's own login (\(login.authMethod ?? "claude.ai")). nMLX only forwards it.")
        }
        return String(localized: "integrations.claude.login.hint",
                      defaultValue: "Sign in once with Claude Code; nMLX never stores credentials.")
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
