import XCTest
@testable import Wardex

final class ShellEnvWriterTests: XCTestCase {
    private var tempHome: URL!
    private var oldPath: String?

    override func setUpWithError() throws {
        let dir = FileManager.default.temporaryDirectory
            .appendingPathComponent("ShellEnvWriterTests-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        tempHome = dir
        oldPath = getenv("PATH").map { String(cString: $0) }
        ShellEnvWriter.homeOverrideForTests = dir
        ShellEnvWriter.shellOverrideForTests = "/bin/zsh"
        ShellEnvWriter.publicBinDirsOverrideForTests = []
        ShellEnvWriter.cliPathPrefsURLOverrideForTests = dir
            .appendingPathComponent("prefs", isDirectory: true)
            .appendingPathComponent("cli-path-prefs.json")
        setenv("PATH", "/usr/bin", 1)
    }

    override func tearDownWithError() throws {
        ShellEnvWriter.homeOverrideForTests = nil
        ShellEnvWriter.shellOverrideForTests = nil
        ShellEnvWriter.publicBinDirsOverrideForTests = nil
        ShellEnvWriter.cliPathPrefsURLOverrideForTests = nil
        if let oldPath {
            setenv("PATH", oldPath, 1)
        }
        if let tempHome {
            try? FileManager.default.removeItem(at: tempHome)
        }
    }

    func testEnsureCLIShimWritesExecutableWrapperWithoutEditingShellFiles() throws {
        let appURL = try makeFakeAppURL()

        let result = try ShellEnvWriter.ensureCLIShim(appBundleURL: appURL)

        let shim = tempHome
            .appendingPathComponent(".wardex", isDirectory: true)
            .appendingPathComponent("bin", isDirectory: true)
            .appendingPathComponent("wardex")
        XCTAssertTrue(FileManager.default.isExecutableFile(atPath: shim.path))
        let shimText = try String(contentsOf: shim, encoding: .utf8)
        XCTAssertTrue(shimText.contains("Contents/MacOS/wardex-cli"))
        XCTAssertTrue(shimText.contains("exec "))

        let zshrc = tempHome.appendingPathComponent(".zshrc")
        XCTAssertFalse(FileManager.default.fileExists(atPath: zshrc.path))
        if case .needsShellPathPrompt = result {
            // Expected: rc edits require an explicit prompt now.
        } else {
            XCTFail("Expected shell PATH prompt when no public bin dir is available")
        }
    }

    /// #2680 — the coordinator probes ~/.wardex/bin/wardex-cluster-python before
    /// anything else. Nothing shipped it, so a peer with the app installed
    /// failed every discovery candidate and was reported as "worker runtime is
    /// not installed".
    func testEnsureCLIShimAlsoPublishesTheClusterInterpreter() throws {
        let appURL = try makeFakeAppURL()

        try ShellEnvWriter.ensureCLIShim(appBundleURL: appURL)

        let shim = tempHome
            .appendingPathComponent(".wardex", isDirectory: true)
            .appendingPathComponent("bin", isDirectory: true)
            .appendingPathComponent("wardex-cluster-python")
        XCTAssertTrue(FileManager.default.isExecutableFile(atPath: shim.path))
        let shimText = try String(contentsOf: shim, encoding: .utf8)
        XCTAssertTrue(shimText.contains("Contents/MacOS/wardex-cluster-python"))
        XCTAssertTrue(shimText.contains("\"$@\""))
        // It must not be the CLI launcher: that one forces -m wardex.cli and can
        // never answer `-c 'import wardex'`.
        XCTAssertFalse(shimText.contains("MacOS/wardex-cli"))
    }

    func testClusterInterpreterShimForwardsArgumentsVerbatim() throws {
        let appURL = try makeFakeAppURL()
        let output = tempHome.appendingPathComponent("cluster-python-args.txt")
        let wrapper = appURL
            .appendingPathComponent("Contents", isDirectory: true)
            .appendingPathComponent("MacOS", isDirectory: true)
            .appendingPathComponent("wardex-cluster-python")
        try """
        #!/bin/sh
        printf "%s" "$*" > \(shellQuote(output.path))
        """.write(to: wrapper, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes(
            [.posixPermissions: 0o755],
            ofItemAtPath: wrapper.path
        )

        try ShellEnvWriter.ensureCLIShim(appBundleURL: appURL)

        let shim = tempHome
            .appendingPathComponent(".wardex", isDirectory: true)
            .appendingPathComponent("bin", isDirectory: true)
            .appendingPathComponent("wardex-cluster-python")
        let process = Process()
        process.executableURL = shim
        process.arguments = ["-c", "import wardex"]
        process.environment = ["HOME": tempHome.path, "PATH": "/usr/bin:/bin"]
        try process.run()
        process.waitUntilExit()

        XCTAssertEqual(process.terminationStatus, 0)
        XCTAssertEqual(
            try String(contentsOf: output, encoding: .utf8),
            "-c import wardex"
        )
    }

    /// An older bundle has no cluster wrapper; installing the CLI shim must
    /// still succeed rather than throwing the whole app launch.
    func testMissingClusterInterpreterDoesNotBlockCLIShimInstall() throws {
        let appURL = try makeFakeAppURL(includeClusterPython: false)

        try ShellEnvWriter.ensureCLIShim(appBundleURL: appURL)

        let bin = tempHome
            .appendingPathComponent(".wardex", isDirectory: true)
            .appendingPathComponent("bin", isDirectory: true)
        XCTAssertTrue(
            FileManager.default.isExecutableFile(
                atPath: bin.appendingPathComponent("wardex").path
            )
        )
        XCTAssertFalse(
            FileManager.default.fileExists(
                atPath: bin.appendingPathComponent("wardex-cluster-python").path
            )
        )
    }

    /// #4341: shared bin dirs such as /opt/homebrew/bin belong to package
    /// managers, so a writable one on PATH must stay untouched.
    func testEnsureCLIShimNeverWritesToPublicBin() throws {
        let publicBin = tempHome.appendingPathComponent("public-bin", isDirectory: true)
        try FileManager.default.createDirectory(at: publicBin, withIntermediateDirectories: true)
        ShellEnvWriter.publicBinDirsOverrideForTests = [publicBin]
        setenv("PATH", "\(publicBin.path):/usr/bin", 1)

        let result = try ShellEnvWriter.ensureCLIShim(appBundleURL: try makeFakeAppURL())

        XCTAssertEqual(try FileManager.default.contentsOfDirectory(atPath: publicBin.path), [])
        XCTAssertEqual(result, .needsShellPathPrompt(reason: ""))
        XCTAssertFalse(FileManager.default.fileExists(atPath: tempHome.appendingPathComponent(".zshrc").path))
    }

    /// A Homebrew cask `binary` stanza links the bundle CLI into Homebrew's
    /// bin. A GUI launch does not see that dir on PATH, but must not prompt.
    func testEnsureCLIShimAcceptsCaskLinkToBundleCLI() throws {
        let publicBin = tempHome.appendingPathComponent("public-bin", isDirectory: true)
        try FileManager.default.createDirectory(at: publicBin, withIntermediateDirectories: true)
        ShellEnvWriter.publicBinDirsOverrideForTests = [publicBin]
        let appURL = try makeFakeAppURL()
        let caskLink = publicBin.appendingPathComponent("wardex")
        try FileManager.default.createSymbolicLink(
            at: caskLink,
            withDestinationURL: appURL.appendingPathComponent("Contents/MacOS/wardex-cli")
        )

        let result = try ShellEnvWriter.ensureCLIShim(appBundleURL: appURL)
        try ShellEnvWriter.removeLegacyPublicLink(atPath: caskLink.path)

        XCTAssertEqual(result, .publicCommandReady(path: caskLink.path))
        XCTAssertNotNil(try? FileManager.default.destinationOfSymbolicLink(atPath: caskLink.path))
    }

    /// Older app versions linked the shim into a shared bin dir. The link is
    /// reported for a prompt and removed only on request.
    func testLegacyPublicLinkIsReportedAndRemovedOnRequest() throws {
        let publicBin = tempHome.appendingPathComponent("public-bin", isDirectory: true)
        try FileManager.default.createDirectory(at: publicBin, withIntermediateDirectories: true)
        ShellEnvWriter.publicBinDirsOverrideForTests = [publicBin]
        let shim = tempHome
            .appendingPathComponent(".wardex", isDirectory: true)
            .appendingPathComponent("bin", isDirectory: true)
            .appendingPathComponent("wardex")
        let legacyLink = publicBin.appendingPathComponent("wardex")
        try FileManager.default.createSymbolicLink(at: legacyLink, withDestinationURL: shim)

        let result = try ShellEnvWriter.ensureCLIShim(appBundleURL: try makeFakeAppURL())

        XCTAssertEqual(result, .legacyPublicLink(path: legacyLink.path, shellPathInstalled: false))
        XCTAssertNotNil(try? FileManager.default.destinationOfSymbolicLink(atPath: legacyLink.path))

        try ShellEnvWriter.removeLegacyPublicLink(atPath: legacyLink.path)

        XCTAssertNil(try? FileManager.default.destinationOfSymbolicLink(atPath: legacyLink.path))
        XCTAssertTrue(FileManager.default.isExecutableFile(atPath: shim.path))
    }

    func testEnsureCLIShimDoesNotOverwriteExistingPublicCommand() throws {
        let publicBin = tempHome.appendingPathComponent("public-bin", isDirectory: true)
        try FileManager.default.createDirectory(at: publicBin, withIntermediateDirectories: true)
        ShellEnvWriter.publicBinDirsOverrideForTests = [publicBin]
        setenv("PATH", "\(publicBin.path):/usr/bin", 1)
        let existing = publicBin.appendingPathComponent("wardex")
        try "#!/bin/sh\n".write(to: existing, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: existing.path)

        let result = try ShellEnvWriter.ensureCLIShim(appBundleURL: try makeFakeAppURL())

        let text = try String(contentsOf: existing, encoding: .utf8)
        XCTAssertEqual(text, "#!/bin/sh\n")
        if case .needsShellPathPrompt(let reason) = result {
            XCTAssertTrue(reason.contains("different wardex install"))
        } else {
            XCTFail("Expected shell PATH prompt when public command conflicts")
        }
    }

    func testExplicitShellPathExportIsIdempotent() throws {
        try ShellEnvWriter.ensureShellPathExport()
        try ShellEnvWriter.ensureShellPathExport()

        let zshrc = tempHome.appendingPathComponent(".zshrc")
        let rcText = try String(contentsOf: zshrc, encoding: .utf8)
        XCTAssertTrue(rcText.contains("# Wardex: CLI shim path begin"))
        XCTAssertTrue(rcText.contains("$HOME/.wardex/bin"))
        let count = rcText.components(separatedBy: "# Wardex: CLI shim path begin").count - 1
        XCTAssertEqual(count, 1)
    }

    func testShimExportsBootstrapBasePath() throws {
        let appURL = try makeFakeAppURL()
        let output = tempHome.appendingPathComponent("base-path-output.txt")
        let cli = appURL
            .appendingPathComponent("Contents", isDirectory: true)
            .appendingPathComponent("MacOS", isDirectory: true)
            .appendingPathComponent("wardex-cli")
        try """
        #!/bin/sh
        printf "%s" "$WARDEX_BASE_PATH" > \(shellQuote(output.path))
        """.write(to: cli, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: cli.path)

        try ShellEnvWriter.ensureCLIShim(appBundleURL: appURL)

        let support = tempHome
            .appendingPathComponent("Library", isDirectory: true)
            .appendingPathComponent("Application Support", isDirectory: true)
            .appendingPathComponent("Wardex", isDirectory: true)
        try FileManager.default.createDirectory(at: support, withIntermediateDirectories: true)
        try "/tmp/custom-wardex\n".write(
            to: support.appendingPathComponent("base-path"),
            atomically: true,
            encoding: .utf8
        )

        let shim = tempHome
            .appendingPathComponent(".wardex", isDirectory: true)
            .appendingPathComponent("bin", isDirectory: true)
            .appendingPathComponent("wardex")
        let process = Process()
        process.executableURL = shim
        process.environment = [
            "HOME": tempHome.path,
            "PATH": "/usr/bin:/bin",
        ]
        try process.run()
        process.waitUntilExit()

        XCTAssertEqual(process.terminationStatus, 0)
        XCTAssertEqual(try String(contentsOf: output, encoding: .utf8), "/tmp/custom-wardex")
    }

    func testEnsureCLIShimSkipsPromptWhenShellExportInstalled() throws {
        try ShellEnvWriter.ensureShellPathExport()

        let result = try ShellEnvWriter.ensureCLIShim(appBundleURL: try makeFakeAppURL())

        let shim = tempHome
            .appendingPathComponent(".wardex", isDirectory: true)
            .appendingPathComponent("bin", isDirectory: true)
            .appendingPathComponent("wardex")
        XCTAssertEqual(result, .publicCommandReady(path: shim.path))
    }

    func testDismissForeverPreferenceRoundTrips() throws {
        XCTAssertFalse(ShellEnvWriter.shouldSuppressCLIPathPrompt())

        ShellEnvWriter.suppressCLIPathPromptForever()

        XCTAssertTrue(ShellEnvWriter.shouldSuppressCLIPathPrompt())
    }

    private func makeFakeAppURL(includeClusterPython: Bool = true) throws -> URL {
        let appURL = tempHome
            .appendingPathComponent("Apps", isDirectory: true)
            .appendingPathComponent("Wardex.app", isDirectory: true)
        let macOS = appURL
            .appendingPathComponent("Contents", isDirectory: true)
            .appendingPathComponent("MacOS", isDirectory: true)
        try FileManager.default.createDirectory(
            at: macOS,
            withIntermediateDirectories: true
        )
        var names = ["wardex-cli"]
        if includeClusterPython {
            names.append("wardex-cluster-python")
        }
        for name in names {
            let executable = macOS.appendingPathComponent(name)
            try "#!/bin/sh\n".write(to: executable, atomically: true, encoding: .utf8)
            try FileManager.default.setAttributes(
                [.posixPermissions: 0o755],
                ofItemAtPath: executable.path
            )
        }
        return appURL
    }

    private func shellQuote(_ value: String) -> String {
        if value.isEmpty { return "''" }
        return "'" + value.replacingOccurrences(of: "'", with: "'\"'\"'") + "'"
    }
}
