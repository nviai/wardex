// Menu bar "Pause Agent Hooks" kill switch: the marker file the app writes
// and the `wardex hook` shim / server read (wardex/agent_hooks/config.py).

import AppKit
import XCTest
@testable import Wardex

final class AgentHooksPauseSwitchTests: XCTestCase {
    private var root: URL!
    private var base: String { root.appendingPathComponent("base").path }
    private var home: URL { root.appendingPathComponent("home", isDirectory: true) }

    override func setUpWithError() throws {
        root = FileManager.default.temporaryDirectory
            .appendingPathComponent("AgentHooksPauseSwitchTests-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: home, withIntermediateDirectories: true)
    }

    override func tearDownWithError() throws {
        if let root { try? FileManager.default.removeItem(at: root) }
    }

    private func write(_ json: String, to url: URL) throws {
        try FileManager.default.createDirectory(at: url.deletingLastPathComponent(),
                                                withIntermediateDirectories: true)
        try Data(json.utf8).write(to: url)
    }

    func testPauseWritesMarkerTheShimReadsAndResumeRemovesIt() throws {
        XCTAssertFalse(AgentHooksPauseSwitch.isPaused(basePath: base))
        // Creates the base dir if needed, like the Python helper.
        try AgentHooksPauseSwitch.setPaused(true, basePath: base, now: Date(timeIntervalSince1970: 100))
        let url = AgentHooksPauseSwitch.markerURL(basePath: base)
        XCTAssertEqual(url.lastPathComponent, "agent_hooks.paused")
        XCTAssertTrue(AgentHooksPauseSwitch.isPaused(basePath: base))
        let body = try JSONSerialization.jsonObject(with: Data(contentsOf: url)) as? [String: Any]
        XCTAssertEqual(body?["by"] as? String, "app")
        XCTAssertEqual(body?["paused_at"] as? Double, 100)
        let perms = try FileManager.default.attributesOfItem(atPath: url.path)[.posixPermissions] as? Int
        XCTAssertEqual(perms, 0o600)

        try AgentHooksPauseSwitch.setPaused(true, basePath: base)  // idempotent
        try AgentHooksPauseSwitch.setPaused(false, basePath: base)
        try AgentHooksPauseSwitch.setPaused(false, basePath: base)
        XCTAssertFalse(AgentHooksPauseSwitch.isPaused(basePath: base))
    }

    func testPauseNeverTouchesAgentHooksJSON() throws {
        let settings = URL(fileURLWithPath: base).appendingPathComponent("agent_hooks.json")
        try write(#"{"enabled": true, "fail_policy": "closed"}"#, to: settings)
        let before = try Data(contentsOf: settings)
        try AgentHooksPauseSwitch.setPaused(true, basePath: base)
        XCTAssertEqual(try Data(contentsOf: settings), before)
        XCTAssertTrue(AgentHooksPauseSwitch.masterEnabled(basePath: base))
    }

    func testMenuHiddenUntilHooksAreInUse() throws {
        XCTAssertEqual(AgentHooksPauseSwitch.menuState(basePath: base, home: home),
                       .init(visible: false, paused: false))

        let settings = URL(fileURLWithPath: base).appendingPathComponent("agent_hooks.json")
        try write(#"{"enabled": false}"#, to: settings)
        XCTAssertFalse(AgentHooksPauseSwitch.menuState(basePath: base, home: home).visible)
        try write(#"{"enabled": true}"#, to: settings)
        XCTAssertEqual(AgentHooksPauseSwitch.menuState(basePath: base, home: home),
                       .init(visible: true, paused: false))
        try write("{not json", to: settings)
        XCTAssertFalse(AgentHooksPauseSwitch.masterEnabled(basePath: base))

        // Paused always shows the item, so the user can resume.
        try AgentHooksPauseSwitch.setPaused(true, basePath: base)
        XCTAssertEqual(AgentHooksPauseSwitch.menuState(basePath: base, home: home),
                       .init(visible: true, paused: true))
    }

    func testInstalledHooksMakeTheItemVisible() throws {
        let claude = home.appendingPathComponent(".claude/settings.json")
        // Someone else's hook only: not ours.
        try write(#"""
        {"hooks": {"PreToolUse": [{"matcher": "Edit", "hooks": [{"type": "command", "command": "prettier"}]}]}}
        """#, to: claude)
        XCTAssertFalse(AgentHooksPauseSwitch.hooksInstalled(home: home))

        // Exec form the installer writes for Claude Code.
        try write(#"""
        {"model": "x", "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
          {"type": "command", "command": "/Users/me/.wardex/bin/wardex",
           "args": ["hook", "pre-tool-use", "--agent", "claude"], "timeout": 10}]}]}}
        """#, to: claude)
        XCTAssertTrue(AgentHooksPauseSwitch.hooksInstalled(home: home))
        XCTAssertTrue(AgentHooksPauseSwitch.menuState(basePath: base, home: home).visible)

        try FileManager.default.removeItem(at: claude)
        // Codex shell-string form and the manual HTTP form.
        let codex = home.appendingPathComponent(".codex/hooks.json")
        try write(#"""
        {"hooks": {"SessionStart": [{"hooks": [{"type": "command",
          "command": "/Users/me/.wardex/bin/wardex hook session-start --agent codex"}]}]}}
        """#, to: codex)
        XCTAssertTrue(AgentHooksPauseSwitch.hooksInstalled(home: home))
        XCTAssertTrue(AgentHooksPauseSwitch.isWardexHandler(
            ["type": "http", "url": "http://127.0.0.1:8000/v1/hooks/claude/post-tool-use"]))
        XCTAssertFalse(AgentHooksPauseSwitch.isWardexHandler(["type": "command", "command": "wardex serve"]))
        // The sh/curl shim the installer writes under any base path.
        XCTAssertTrue(AgentHooksPauseSwitch.isWardexHandler(
            ["type": "command", "command": "/Volumes/data/base/hooks/wardex-hook",
             "args": ["hook", "pre-tool-use", "--agent", "claude"]]))
        XCTAssertTrue(AgentHooksPauseSwitch.isWardexHandler(
            ["type": "command", "command": "/Volumes/data/base/hooks/wardex-hook hook session-start --agent codex"]))
    }

    @MainActor
    func testMenuItemReflectsState() {
        let item = NSMenuItem(title: "Pause Agent Hooks", action: nil, keyEquivalent: "")
        MenubarController.apply(.init(visible: false, paused: false), to: item)
        XCTAssertTrue(item.isHidden)
        XCTAssertFalse(item.isEnabled)
        MenubarController.apply(.init(visible: true, paused: false), to: item)
        XCTAssertFalse(item.isHidden)
        XCTAssertEqual(item.state, .off)
        MenubarController.apply(.init(visible: true, paused: true), to: item)
        XCTAssertEqual(item.state, .on)
        XCTAssertTrue(item.isEnabled)
    }

    @MainActor
    func testScreenVMTogglesMarker() throws {
        let vm = AgentHooksScreenVM()
        vm.basePathOverride = base
        vm.refreshPause()
        XCTAssertFalse(vm.paused)
        vm.setPaused(true)
        XCTAssertTrue(vm.paused)
        XCTAssertTrue(AgentHooksPauseSwitch.isPaused(basePath: base))
        // A change made elsewhere (menu bar, `wardex hooks resume`) shows up on refresh.
        try AgentHooksPauseSwitch.setPaused(false, basePath: base)
        vm.refreshPause()
        XCTAssertFalse(vm.paused)
    }
}

/// "Reset to recommended": the snapshot's `recommended_modes` and the
/// features whose saved mode differs from it.
final class AgentHooksRecommendedModesTests: XCTestCase {
    private func snapshot(recommended: Bool) throws -> AgentHooksSnapshotDTO {
        let recommendedJSON = recommended ? """
        , "recommended_modes": {"output_compress": "on", "cmd_rewrite": "shadow", "bash_risk": "on"}
        """ : ""
        let json = """
        {
          "settings": {
            "enabled": true, "fail_policy": "open",
            "agents": {"claude_code": true, "codex": true},
            "metrics_enabled": true, "retention_days": 90,
            "features": {
              "output_compress": {"mode": "shadow", "threshold_tokens": 9000},
              "cmd_rewrite": {"mode": "shadow"},
              "bash_risk": {"mode": "off"}
            },
            "projects": []
          },
          "agents": {"claude": {"agent": "claude", "path": "/x", "installed": true}},
          "settings_path": "/tmp/base/agent_hooks.json"\(recommendedJSON)
        }
        """
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(AgentHooksSnapshotDTO.self, from: Data(json.utf8))
    }

    @MainActor
    func testFeaturesOffRecommended() throws {
        let snap = try snapshot(recommended: true)
        // Dictionary keys stay snake_case, like the features dictionary.
        XCTAssertEqual(snap.recommendedModes?["output_compress"], "on")
        let vm = AgentHooksScreenVM()
        vm.apply(snap)
        XCTAssertEqual(vm.recommendedMode(of: "bash_risk"), "on")
        XCTAssertEqual(Set(vm.featuresOffRecommended.map(\.id)), ["output_compress", "bash_risk"])
    }

    @MainActor
    func testOlderServerHasNoRecommendedModes() throws {
        let vm = AgentHooksScreenVM()
        vm.apply(try snapshot(recommended: false))
        XCTAssertNil(vm.recommendedModes)
        XCTAssertTrue(vm.featuresOffRecommended.isEmpty)
    }
}
