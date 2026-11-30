// Agent hooks kill switch — `<basePath>/agent_hooks.paused`.
//
// Mirrors wardex/agent_hooks/config.py (PAUSE_FILENAME, set_hooks_paused). While
// the marker exists:
//   • command hooks (`<base>/hooks/wardex-hook`, `wardex hook`: Claude Code's Bash
//     PreToolUse and SessionStart, every Codex hook, every hook under fail
//     policy "closed") return at once without calling the server;
//   • Claude Code's http hooks (the rest, under fail policy "open") still POST
//     to the server, which answers "no opinion". With the server stopped the
//     request fails at once and Claude Code goes on (a failed http hook is a
//     non-blocking error). With the server hung, each one waits for its 10 s
//     timeout (install.py HOOK_TIMEOUT_S) before Claude Code goes on.
// The menu bar item writes the file directly, so pausing works without the
// server — the reason a kill switch exists.
//
// The marker is separate from agent_hooks.json on purpose: that file is the
// server's/CLI's settings document, and the app only reads it here (to decide
// whether to show the menu item).

import Foundation

enum AgentHooksPauseSwitch {
    static let fileName = "agent_hooks.paused"
    static let settingsFileName = "agent_hooks.json"

    /// What the menu bar shows: the item is hidden until hooks are in use
    /// (master on or installed in an agent), but always shown while paused
    /// so the user can resume.
    struct MenuState: Equatable {
        var visible: Bool
        var paused: Bool
    }

    static func markerURL(basePath: String) -> URL {
        URL(fileURLWithPath: basePath, isDirectory: true).appendingPathComponent(fileName)
    }

    static func isPaused(basePath: String) -> Bool {
        FileManager.default.fileExists(atPath: markerURL(basePath: basePath).path)
    }

    /// Create (paused) or remove (resumed) the marker. Idempotent.
    static func setPaused(_ paused: Bool, basePath: String, now: Date = Date()) throws {
        let url = markerURL(basePath: basePath)
        let fm = FileManager.default
        if !paused {
            if fm.fileExists(atPath: url.path) {
                try fm.removeItem(at: url)
            }
            return
        }
        try fm.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        let body: [String: Any] = ["paused_at": now.timeIntervalSince1970, "by": "app"]
        let data = try JSONSerialization.data(withJSONObject: body)
        try data.write(to: url, options: .atomic)
        try? fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
    }

    /// Master switch from agent_hooks.json (read only; missing/garbled = off).
    static func masterEnabled(basePath: String) -> Bool {
        let url = URL(fileURLWithPath: basePath, isDirectory: true)
            .appendingPathComponent(settingsFileName)
        guard let data = try? Data(contentsOf: url),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
        else { return false }
        switch object["enabled"] {
        case let flag as Bool: return flag
        case let text as String: return ["1", "true", "yes", "on"].contains(text.lowercased())
        default: return false
        }
    }

    /// The agent config files Wardex's installer writes (install.py AGENT_FILES).
    static func agentConfigURLs(home: URL) -> [URL] {
        [
            home.appendingPathComponent(".claude/settings.json"),
            home.appendingPathComponent(".codex/hooks.json"),
        ]
    }

    /// True when any agent config holds an Wardex hook handler. Same test as
    /// install.py `is_wardex_handler`: a command running `wardex … hook … --agent`
    /// (or the `…/wardex-hook hook … --agent` shim) or an HTTP hook pointing at
    /// `/v1/hooks/`.
    static func hooksInstalled(home: URL) -> Bool {
        agentConfigURLs(home: home).contains { url in
            guard let data = try? Data(contentsOf: url),
                  let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let hooks = object["hooks"] as? [String: Any]
            else { return false }
            return hooks.values.contains { groups in
                (groups as? [[String: Any]] ?? []).contains { group in
                    (group["hooks"] as? [[String: Any]] ?? []).contains(where: isWardexHandler)
                }
            }
        }
    }

    static func isWardexHandler(_ handler: [String: Any]) -> Bool {
        switch handler["type"] as? String {
        case "http":
            return (handler["url"] as? String ?? "").contains("/v1/hooks/")
        case "command":
            var parts = [handler["command"] as? String ?? ""]
            parts += (handler["args"] as? [Any] ?? []).map { "\($0)" }
            let text = parts.joined(separator: " ")
            return " \(text) ".contains(" hook ") && text.contains("--agent") && text.contains("wardex")
        default:
            return false
        }
    }

    static func menuState(basePath: String, home: URL) -> MenuState {
        let paused = isPaused(basePath: basePath)
        let inUse = paused || masterEnabled(basePath: basePath) || hooksInstalled(home: home)
        return MenuState(visible: inUse, paused: paused)
    }
}

extension Notification.Name {
    /// Posted after the app flips the kill switch so other surfaces (the
    /// Agent Hooks screen, the menu bar) refresh without polling.
    static let agentHooksPauseDidChange = Notification.Name("WardexAgentHooksPauseDidChange")
}
