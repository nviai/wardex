// Codex route rows inside Integrations → Codex: Local / ChatGPT / Auto, the
// user's own ChatGPT login (as Codex keeps it), plan quota, and the local
// model Auto switches to when the plan is used up. Backed by
// /admin/api/gateway/codex.
//
// Wardex never handles the ChatGPT login: "Log In…" opens Terminal with
// `codex login`, and the signed-in state is only whether Codex saved a login
// file (a keychain login is not visible, so "not found" is a hint).
//
// The route is the default for `wardex codex` without --route; a running
// session keeps the route it started with.

import AppKit
import SwiftUI

/// One plan window as the rows draw it.
struct CodexQuotaWindow: Equatable {
    let name: String       // "primary" | "secondary"
    let label: String      // "5h", "weekly", ...
    let fraction: Double?  // 0...1+, nil before the first reading
    let reset: Double?     // epoch seconds
}

@MainActor
@Observable
final class CodexGatewayVM {
    private(set) var status: CodexGatewayStatusDTO?
    var lastError: String?
    private(set) var isSaving = false

    var mode: String { status?.config.mode ?? "codex" }
    var localModel: String? { status?.config.localModel }

    func load(client: WardexClient) async {
        do {
            status = try await client.getCodexGateway()
            lastError = nil
        } catch {
            lastError = error.wardexDescription
        }
    }

    func apply(client: WardexClient, _ patch: CodexGatewayPatch) async {
        isSaving = true
        defer { isSaving = false }
        do {
            status = try await client.updateCodexGateway(patch)
            lastError = nil
        } catch {
            lastError = error.wardexDescription
        }
    }

    func setMode(_ mode: String, client: WardexClient) async {
        guard mode != self.mode || status == nil else { return }
        await apply(client: client, CodexGatewayPatch(routeMode: mode))
    }

    /// "" clears the model on the server.
    func setLocalModel(_ model: String, client: WardexClient) async {
        guard model != (localModel ?? "") else { return }
        await apply(client: client, CodexGatewayPatch(localModel: model))
    }

    func setThreshold(key: String, client: WardexClient) async {
        guard let percent = Double(key) else { return }
        await apply(client: client, CodexGatewayPatch(proactiveThreshold: percent / 100))
    }

    // MARK: derived

    /// The active limit family's windows, short window first. Before the
    /// first request the usual 5h and weekly windows show empty.
    var windows: [CodexQuotaWindow] {
        let quota = status?.quota
        let limits = quota?.limits ?? [:]
        let family = quota?.activeLimit.flatMap { limits[$0] }
            ?? limits["codex"]
            ?? limits.keys.sorted().first.flatMap { limits[$0] }
        guard let family, !family.isEmpty else {
            return [
                CodexQuotaWindow(name: "primary", label: "5h", fraction: nil, reset: nil),
                CodexQuotaWindow(name: "secondary", label: "weekly", fraction: nil, reset: nil),
            ]
        }
        return family.keys.sorted().map { name in
            let window = family[name]!
            return CodexQuotaWindow(
                name: name,
                label: window.label ?? (name == "primary" ? "5h" : "weekly"),
                fraction: window.usedPercent.map { $0 / 100 },
                reset: window.reset
            )
        }
    }

    /// Codex is installed but no saved login was found: show `codex login`.
    var needsLogin: Bool {
        guard let login = status?.codexLogin else { return false }
        return login.installed && !login.loggedIn
    }

    /// "cloud 12 · local 3 · fallback 1", omitting zero counts.
    var countsSummary: String? {
        let counters = status?.counters ?? [:]
        let parts = ["cloud", "local", "fallback", "error"].compactMap { key -> String? in
            guard let n = counters[key], n > 0 else { return nil }
            return "\(key) \(n)"
        }
        return parts.isEmpty ? nil : parts.joined(separator: " · ")
    }

    static func thresholdKey(_ value: Double) -> String {
        value >= 0.999 ? "100" : value <= 0.9 ? "90" : "95"
    }

    static func time(_ epoch: Double) -> String {
        let date = Date(timeIntervalSince1970: epoch)
        let formatter = DateFormatter()
        formatter.dateFormat = Calendar.current.isDateInToday(date) ? "HH:mm" : "EEE HH:mm"
        return formatter.string(from: date)
    }

    /// Opens Terminal with `codex login`; no Automation permission needed.
    func openLogin() {
        let url = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".wardex/codex-login.command")
        let script = """
        #!/bin/zsh -l
        echo "Sign in to Codex with ChatGPT. Wardex never sees your credentials."
        codex login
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

struct CodexRouteRows: View {
    @Bindable var gw: CodexGatewayVM
    @Bindable var vm: IntegrationsScreenVM
    let client: WardexClient

    @Environment(\.wardexTheme) private var theme

    var body: some View {
        Row(label: String(localized: "integrations.codex.route", defaultValue: "Route"),
            sublabel: routeSublabel) {
            Segmented(
                selection: Binding(
                    get: { gw.mode },
                    set: { mode in Task { await gw.setMode(mode, client: client) } }
                ),
                options: [
                    ("local", String(localized: "integrations.codex.route.local", defaultValue: "Local")),
                    ("codex", String(localized: "integrations.codex.route.chatgpt", defaultValue: "ChatGPT")),
                    ("auto", String(localized: "integrations.codex.route.auto", defaultValue: "Auto")),
                ]
            )
            .frame(width: 210)
        }
        .task {
            while !Task.isCancelled {
                await gw.load(client: client)
                try? await Task.sleep(for: .seconds(5))
            }
        }
        if gw.mode != "local" {
            loginRow
            quotaRow
        }
        Row(label: gw.mode == "auto"
                ? String(localized: "integrations.codex.local_model.fallback", defaultValue: "Local fallback model")
                : String(localized: "integrations.codex.local_model", defaultValue: "Local model"),
            sublabel: modelSublabel,
            warning: gw.mode == "auto" && gw.localModel == nil
                ? String(localized: "integrations.codex.local_model.missing",
                         defaultValue: "No local model: Auto returns the plan's limit error instead of switching.")
                : nil) {
            Popup(
                selection: Binding(
                    get: { gw.localModel ?? "" },
                    set: { model in
                        vm.codexModel = model
                        Task { await gw.setLocalModel(model, client: client) }
                    }
                ),
                width: .controlMedium,
                options: vm.modelOptions
            )
        }
        if gw.mode == "auto" {
            Row(label: String(localized: "integrations.codex.switch_early", defaultValue: "Switch to local at"),
                sublabel: String(localized: "integrations.codex.switch_early.sub",
                                 defaultValue: "Plan usage (5h or weekly) at which new requests move to the local model.")) {
                Segmented(
                    selection: Binding(
                        get: { CodexGatewayVM.thresholdKey(gw.status?.config.proactiveThreshold ?? 0.95) },
                        set: { key in Task { await gw.setThreshold(key: key, client: client) } }
                    ),
                    options: [("90", "90%"), ("95", "95%"),
                              ("100", String(localized: "integrations.codex.switch_early.block", defaultValue: "Limit"))]
                )
                .frame(width: 190)
            }
            lastFallbackRow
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

    private var loginRow: some View {
        let login = gw.status?.codexLogin
        let signedIn = login?.loggedIn == true
        return Row(label: String(localized: "integrations.codex.login", defaultValue: "ChatGPT account"),
                   sublabel: loginSublabel(login)) {
            HStack(spacing: 8) {
                StatusPill(status: .custom(
                    color: signedIn ? theme.greenDot : theme.amberDot,
                    label: signedIn
                        ? String(localized: "integrations.codex.login.on", defaultValue: "Login found")
                        : String(localized: "integrations.codex.login.off", defaultValue: "No login found"),
                    fillBg: true
                ))
                if login?.installed != false {
                    Button(signedIn
                           ? String(localized: "integrations.codex.login.switch", defaultValue: "Switch Account…")
                           : String(localized: "integrations.codex.login.button", defaultValue: "Log In…")) {
                        gw.openLogin()
                    }
                    .buttonStyle(.wardex(.normal, size: .small))
                }
                Button {
                    Task { await gw.load(client: client) }
                } label: {
                    Image(systemName: "arrow.clockwise")
                }
                .buttonStyle(.wardex(.plain, size: .small))
                .help(String(localized: "integrations.codex.login.refresh", defaultValue: "Check again"))
            }
        }
    }

    private var quotaRow: some View {
        Row(label: String(localized: "integrations.codex.quota", defaultValue: "ChatGPT quota"),
            sublabel: quotaSublabel) {
            VStack(alignment: .trailing, spacing: 5) {
                ForEach(gw.windows, id: \.name) { quotaBar($0) }
            }
        }
    }

    private func quotaBar(_ window: CodexQuotaWindow) -> some View {
        let value = window.fraction
        let color = (value ?? 0) >= 0.95 ? theme.redDot : (value ?? 0) >= 0.8 ? theme.amberDot : theme.greenDot
        return HStack(spacing: 8) {
            Text(window.label)
                .font(.wardexMono(DesignTokens.FontSize.subheadline))
                .foregroundStyle(theme.textSecondary)
            ProgressBar(progress: min(value ?? 0, 1), tint: color)
                .frame(width: 120)
            Text(value.map { "\(Int(($0 * 100).rounded()))%" } ?? "–")
                .font(.wardexMono(DesignTokens.FontSize.subheadline))
                .frame(width: 38, alignment: .trailing)
            Text(window.reset.map { "↻ " + CodexGatewayVM.time($0) } ?? "")
                .font(.wardexText(DesignTokens.FontSize.subheadline))
                .foregroundStyle(theme.textTertiary)
                .frame(width: 92, alignment: .leading)
        }
    }

    private var lastFallbackRow: some View {
        let event = gw.status?.lastFallback
        return Row(label: String(localized: "integrations.codex.last_fallback", defaultValue: "Last switch to local"),
                   sublabel: event.map { e in CodexGatewayVM.time(e.at) + (e.model.isEmpty ? "" : " · \(e.model)") }) {
            Text(event.map { $0.detail.isEmpty ? "–" : $0.detail }
                 ?? String(localized: "integrations.codex.last_fallback.none", defaultValue: "Not yet"))
                .font(.wardexText(DesignTokens.FontSize.subheadline))
                .foregroundStyle(event == nil ? theme.textTertiary : theme.textSecondary)
                .lineLimit(1)
                .truncationMode(.tail)
                .frame(maxWidth: 300, alignment: .trailing)
        }
    }

    private var lastRouteRow: some View {
        let last = gw.status?.lastRoute
        return Row(label: String(localized: "integrations.codex.last_route", defaultValue: "Last request"),
                   sublabel: gw.countsSummary) {
            if let last {
                HStack(spacing: 6) {
                    StatusPill(status: .custom(
                        color: last.kind == "local" ? theme.blueDot : theme.greenDot,
                        label: last.kind == "local" ? "Local" : "ChatGPT",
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
                Text(String(localized: "integrations.codex.last_route.none",
                            defaultValue: "No requests yet"))
                    .font(.wardexText(DesignTokens.FontSize.subheadline))
                    .foregroundStyle(theme.textTertiary)
            }
        }
    }

    // MARK: text

    private var routeSublabel: String {
        switch gw.mode {
        case "local":
            return String(localized: "integrations.codex.route.local.sub",
                          defaultValue: "Every request runs on a local model. Default for `wardex codex`.")
        case "auto":
            return String(localized: "integrations.codex.route.auto.sub",
                          defaultValue: "Your ChatGPT plan first; when its Codex quota runs out, the local model until it resets. Default for `wardex codex`.")
        default:
            return String(localized: "integrations.codex.route.chatgpt.sub",
                          defaultValue: "Plain Codex with your ChatGPT login, not through Wardex. Default for `wardex codex`.")
        }
    }

    private var modelSublabel: String {
        gw.mode == "auto"
            ? String(localized: "integrations.codex.local_model.fallback.sub",
                     defaultValue: "Serves Codex while the plan's quota is used up, until it resets.")
            : String(localized: "integrations.codex.local_model.sub",
                     defaultValue: "Used by `wardex launch codex` and the Codex desktop app.")
    }

    private var quotaSublabel: String? {
        guard let quota = gw.status?.quota else { return nil }
        if let until = quota.blockedUntil {
            return (quota.blockReason ?? "Blocked") + " · until " + CodexGatewayVM.time(until)
        }
        if quota.updatedAt == nil {
            return gw.mode == "auto"
                ? String(localized: "integrations.codex.quota.unknown",
                         defaultValue: "Shown after the first request through `wardex codex --route auto`.")
                : String(localized: "integrations.codex.quota.direct",
                         defaultValue: "Tracked only on the Auto route (ChatGPT goes direct).")
        }
        return quota.planType.map { "Plan: \($0)" }
    }

    private func loginSublabel(_ login: CodexLoginDTO?) -> String {
        guard let login else { return "" }
        if !login.installed {
            return String(localized: "integrations.codex.login.missing",
                          defaultValue: "The Codex CLI is not installed (github.com/openai/codex).")
        }
        if login.loggedIn {
            return String(localized: "integrations.codex.login.found",
                          defaultValue: "Codex's own ChatGPT login. Wardex only forwards it.")
        }
        return String(localized: "integrations.codex.login.hint",
                      defaultValue: "Run `codex login` once (Sign in with ChatGPT). A login kept in the keychain is not detected here.")
    }
}
