// Codex gateway rows: /admin/api/gateway/codex decoding (the JSON shape of
// wardex/gateway/codex_service.py CodexGateway.status plus codex_login) and
// CodexGatewayVM's load / save / derived state.

import XCTest
@testable import Wardex

private let statusJSON = """
{
  "config": {"mode": "auto", "local_model": "qwen-local",
             "proactive_threshold": 0.9,
             "upstream_url": "https://chatgpt.com/backend-api/codex"},
  "quota": {
    "updated_at": 1800000000.0, "active_limit": "codex", "limit_name": null,
    "reached_type": null, "plan_type": "plus",
    "limits": {"codex": {
      "secondary": {"used_percent": 10.0, "window_minutes": 10080.0,
                    "reset": 1800432000.0, "label": "weekly"},
      "primary": {"used_percent": 42.5, "window_minutes": 300.0,
                  "reset": 1800003600.0, "label": "5h"}
    }},
    "credits": {"has_credits": false, "unlimited": false},
    "blocked_until": null, "block_reason": null
  },
  "counters": {"cloud": 3, "fallback": 1, "local": 2},
  "last_route": {"at": 1800000100.0, "kind": "local", "model": "qwen-local",
                 "detail": "ChatGPT Codex usage limit reached"},
  "last_fallback": {"at": 1800000100.0, "kind": "local", "model": "qwen-local",
                    "detail": "ChatGPT Codex usage limit reached"},
  "events": [{"at": 1800000000.0, "kind": "cloud", "model": "gpt-5.5-codex",
              "detail": ""}],
  "codex_login": {"installed": true, "logged_in": false}
}
"""

/// A server that has not seen a request yet, from before codex_login existed.
private let emptyStatusJSON = """
{
  "config": {"mode": "codex", "local_model": null, "proactive_threshold": 0.95},
  "quota": {"updated_at": null, "active_limit": null, "limit_name": null,
            "reached_type": null, "plan_type": null, "limits": {},
            "credits": null, "blocked_until": null, "block_reason": null},
  "counters": {}, "last_route": null, "events": []
}
"""

final class CodexGatewayDTOTests: XCTestCase {
    private func decode(_ json: String) throws -> CodexGatewayStatusDTO {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(CodexGatewayStatusDTO.self, from: Data(json.utf8))
    }

    func testFullStatusDecodes() throws {
        let status = try decode(statusJSON)
        XCTAssertEqual(status.config.mode, "auto")
        XCTAssertEqual(status.config.localModel, "qwen-local")
        XCTAssertEqual(status.config.proactiveThreshold, 0.9)
        XCTAssertEqual(status.quota.planType, "plus")
        XCTAssertEqual(status.quota.limits["codex"]?["primary"]?.usedPercent, 42.5)
        XCTAssertEqual(status.quota.limits["codex"]?["secondary"]?.label, "weekly")
        XCTAssertEqual(status.quota.credits?.hasCredits, false)
        XCTAssertNil(status.quota.blockedUntil)
        XCTAssertEqual(status.counters["fallback"], 1)
        XCTAssertEqual(status.lastFallback?.detail, "ChatGPT Codex usage limit reached")
        XCTAssertEqual(status.codexLogin, CodexLoginDTO(installed: true, loggedIn: false))
    }

    func testEmptyStatusFromAnOlderServerDecodes() throws {
        let status = try decode(emptyStatusJSON)
        XCTAssertEqual(status.config.mode, "codex")
        XCTAssertNil(status.config.localModel)
        XCTAssertNil(status.config.upstreamUrl)
        XCTAssertTrue(status.quota.limits.isEmpty)
        XCTAssertNil(status.lastFallback)
        XCTAssertNil(status.codexLogin)
    }

    func testPatchEncodesOnlySetFieldsInSnakeCase() throws {
        let encoder = JSONEncoder()
        encoder.keyEncodingStrategy = .convertToSnakeCase
        encoder.outputFormatting = .sortedKeys
        let data = try encoder.encode(CodexGatewayPatch(routeMode: "auto", proactiveThreshold: 0.9))
        XCTAssertEqual(String(decoding: data, as: UTF8.self),
                       #"{"proactive_threshold":0.9,"route_mode":"auto"}"#)
    }
}

@MainActor
final class CodexGatewayVMTests: XCTestCase {
    private var server: CodexGatewayStubServer { CodexGatewayURLProtocol.server }

    private func makeClient() -> (WardexClient, URLSession) {
        server.reset(body: statusJSON)
        server.clearRequests()
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [CodexGatewayURLProtocol.self]
        let session = URLSession(configuration: configuration)
        return (WardexClient(port: 18172, session: session), session)
    }

    func testDefaultsBeforeTheFirstLoad() {
        let gw = CodexGatewayVM()
        XCTAssertEqual(gw.mode, "codex")
        XCTAssertFalse(gw.needsLogin)
        XCTAssertNil(gw.countsSummary)
        XCTAssertEqual(gw.windows.map(\.label), ["5h", "weekly"])
        XCTAssertTrue(gw.windows.allSatisfy { $0.fraction == nil })
    }

    func testLoadDerivesWindowsLoginAndCounts() async {
        let (client, session) = makeClient()
        defer { session.invalidateAndCancel() }
        let gw = CodexGatewayVM()
        await gw.load(client: client)
        XCTAssertNil(gw.lastError)
        XCTAssertEqual(gw.mode, "auto")
        XCTAssertEqual(gw.localModel, "qwen-local")
        XCTAssertEqual(gw.windows, [
            CodexQuotaWindow(name: "primary", label: "5h", fraction: 0.425, reset: 1800003600),
            CodexQuotaWindow(name: "secondary", label: "weekly", fraction: 0.1, reset: 1800432000),
        ])
        XCTAssertTrue(gw.needsLogin)
        XCTAssertEqual(gw.countsSummary, "cloud 3 · local 2 · fallback 1")
        XCTAssertEqual(server.requests.map(\.method), ["GET"])
        XCTAssertEqual(server.requests.first?.path, "/admin/api/gateway/codex")
    }

    func testWindowsFallBackToTheCodexFamily() async {
        let (client, session) = makeClient()
        defer { session.invalidateAndCancel() }
        server.reset(body: statusJSON.replacingOccurrences(
            of: #""active_limit": "codex""#, with: #""active_limit": "other""#))
        let gw = CodexGatewayVM()
        await gw.load(client: client)
        XCTAssertEqual(gw.windows.first?.fraction, 0.425)
    }

    func testSettersSendOnlyChangesAndAdoptTheAnswer() async throws {
        let (client, session) = makeClient()
        defer { session.invalidateAndCancel() }
        let gw = CodexGatewayVM()
        await gw.load(client: client)

        await gw.setMode("auto", client: client)        // unchanged: nothing sent
        await gw.setLocalModel("qwen-local", client: client)
        XCTAssertEqual(server.requests.count, 1)

        server.reset(body: statusJSON.replacingOccurrences(
            of: #""mode": "auto""#, with: #""mode": "local""#))
        await gw.setMode("local", client: client)
        XCTAssertEqual(gw.mode, "local")
        await gw.setLocalModel("", client: client)
        await gw.setThreshold(key: "100", client: client)

        let puts = server.requests.filter { $0.method == "PUT" }
        XCTAssertEqual(puts.map(\.path), Array(repeating: "/admin/api/gateway/codex", count: 3))
        XCTAssertEqual(puts[0].body as NSDictionary, ["route_mode": "local"])
        XCTAssertEqual(puts[1].body as NSDictionary, ["local_model": ""])
        XCTAssertEqual(puts[2].body as NSDictionary, ["proactive_threshold": 1.0])
    }

    func testServerErrorIsShown() async {
        let (client, session) = makeClient()
        defer { session.invalidateAndCancel() }
        server.reset(body: #"{"detail": "Codex gateway is unavailable"}"#, status: 503)
        let gw = CodexGatewayVM()
        await gw.load(client: client)
        XCTAssertNotNil(gw.lastError)
        XCTAssertNil(gw.status)
    }

    func testThresholdKey() {
        XCTAssertEqual(CodexGatewayVM.thresholdKey(0.9), "90")
        XCTAssertEqual(CodexGatewayVM.thresholdKey(0.95), "95")
        XCTAssertEqual(CodexGatewayVM.thresholdKey(1.0), "100")
        XCTAssertEqual(CodexGatewayVM.thresholdKey(0.5), "90")
    }

    func testLauncherCommandFollowsTheRoute() {
        let vm = IntegrationsScreenVM()
        XCTAssertEqual(vm.codexGatewayCommand(route: "local"), vm.codexCommand)
        XCTAssertTrue(vm.codexGatewayCommand(route: "auto").hasSuffix(" codex --route auto"))
        XCTAssertTrue(vm.codexGatewayCommand(route: "codex").hasSuffix(" codex --route codex"))
    }
}

// MARK: - stub server

private struct RecordedRequest {
    let method: String
    let path: String
    let body: [String: Any]
}

private final class CodexGatewayStubServer: @unchecked Sendable {
    private let lock = NSLock()
    private var body = Data()
    private var status = 200
    private var recorded: [RecordedRequest] = []

    var requests: [RecordedRequest] { lock.withLock { recorded } }

    func reset(body json: String, status code: Int = 200) {
        lock.withLock {
            body = Data(json.utf8)
            status = code
        }
    }

    func clearRequests() { lock.withLock { recorded = [] } }

    func respond(to request: URLRequest) -> (Int, Data) {
        var payload: [String: Any] = [:]
        if let data = request.httpBody ?? request.httpBodyStream.map(Self.read),
           let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            payload = object
        }
        return lock.withLock {
            recorded.append(RecordedRequest(method: request.httpMethod ?? "GET",
                                            path: request.url?.path ?? "", body: payload))
            return (status, body)
        }
    }

    private static func read(_ stream: InputStream) -> Data {
        stream.open()
        defer { stream.close() }
        var data = Data()
        var buffer = [UInt8](repeating: 0, count: 4096)
        while stream.hasBytesAvailable {
            let n = stream.read(&buffer, maxLength: buffer.count)
            if n <= 0 { break }
            data.append(buffer, count: n)
        }
        return data
    }
}

private final class CodexGatewayURLProtocol: URLProtocol, @unchecked Sendable {
    static let server = CodexGatewayStubServer()

    override class func canInit(with request: URLRequest) -> Bool { request.url?.port == 18172 }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        let (status, data) = Self.server.respond(to: request)
        let response = HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: nil,
                                       headerFields: ["Content-Type": "application/json"])!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: data)
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}
}
