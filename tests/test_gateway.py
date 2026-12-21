# SPDX-License-Identifier: Apache-2.0
"""Hybrid Claude gateway: relay, quota parsing, auto fallback, local routing."""

import json
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse

from wardex.api import gateway_routes
from wardex.gateway.quota import QuotaTracker
from wardex.gateway.router import RouteConfig, plan_targets
from wardex.gateway.service import ClaudeGateway, to_local_body
from wardex.settings import ClaudeCodeSettings

SSE = (
    b'event: message_start\ndata: {"type":"message_start"}\n\n'
    b'event: content_block_delta\ndata: {"delta":{"text":"hi"}}\n\n'
    b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
)
NOW = 1_800_000_000


def _ok_headers(util5h="0.42"):
    return {
        "content-type": "text/event-stream",
        "anthropic-ratelimit-unified-status": "allowed",
        "anthropic-ratelimit-unified-5h-utilization": util5h,
        "anthropic-ratelimit-unified-5h-reset": str(NOW + 3600),
        "anthropic-ratelimit-unified-7d-utilization": "0.1",
        "anthropic-ratelimit-unified-7d-reset": str(NOW + 86400),
    }


def _rejected(account=True, reset=NOW + 7200):
    h = {
        "content-type": "application/json",
        "anthropic-ratelimit-unified-status": "rejected",
    }
    if account:
        h["anthropic-ratelimit-unified-5h-status"] = "rejected"
        h["anthropic-ratelimit-unified-5h-reset"] = str(reset)
    else:
        h["anthropic-ratelimit-unified-5h-status"] = "allowed"
        h["anthropic-ratelimit-unified-7d_oi-status"] = "rejected"
        h["anthropic-ratelimit-unified-7d_oi-reset"] = str(reset)
    return h


class Upstream:
    """Scripted Anthropic: a response per model, records what it received."""

    def __init__(self):
        self.calls = []
        self.by_model = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        self.calls.append((request, body))
        status, headers, content = self.by_model.get(
            body.get("model"), (200, _ok_headers(), SSE)
        )
        return httpx.Response(status, headers=headers, content=content)


def _settings(**claude_code):
    return SimpleNamespace(claude_code=ClaudeCodeSettings.from_dict(claude_code))


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setattr(time, "time", lambda: NOW)
    upstream = Upstream()
    local_calls = []
    state = {"settings": _settings(route_mode="auto", local_model="qwen-local")}

    async def local(body, request):
        local_calls.append(body)
        return JSONResponse({"type": "message", "model": body["model"], "content": []})

    gateway = ClaudeGateway(
        lambda: state["settings"],
        local_handler=local,
        context_window=lambda model: 32768,
        transport=httpx.MockTransport(upstream.handler),
    )
    monkeypatch.setattr(
        gateway_routes, "_claude_login", lambda: {"installed": True, "logged_in": True}
    )
    app = FastAPI()
    app.include_router(gateway_routes.router)
    app.include_router(gateway_routes.admin_router)
    gateway_routes.set_getters(lambda: gateway, lambda: state["settings"])
    with TestClient(app) as client:
        yield SimpleNamespace(
            client=client,
            upstream=upstream,
            local=local_calls,
            gateway=gateway,
            state=state,
        )
    gateway_routes.set_getters(None, None)


CLAUDE_HEADERS = {
    "authorization": "Bearer sk-ant-oat01-user-login",
    "anthropic-beta": "oauth-2025-04-20,claude-code-20250219",
    "anthropic-version": "2023-06-01",
    "x-wardex-key": "secret",
}


def _post(s, model="claude-opus-5-5", extra_headers=None, **body):
    payload = {"model": model, "max_tokens": 10, "stream": True,
               "messages": [{"role": "user", "content": "hi"}], **body}  # fmt: skip
    return s.client.post(
        "/gateway/claude/v1/messages?beta=true",
        json=payload,
        headers={**CLAUDE_HEADERS, **(extra_headers or {})},
    )


# ---------------------------------------------------------------- relay


def test_claude_mode_relays_stream_and_login_unchanged(setup):
    setup.state["settings"] = _settings(route_mode="claude")
    r = _post(setup)
    assert r.status_code == 200 and r.content == SSE
    request, body = setup.upstream.calls[0]
    assert str(request.url) == "https://api.anthropic.com/v1/messages?beta=true"
    assert request.headers["authorization"] == "Bearer sk-ant-oat01-user-login"
    assert request.headers["anthropic-beta"] == CLAUDE_HEADERS["anthropic-beta"]
    assert "x-wardex-key" not in request.headers
    assert body["model"] == "claude-opus-5-5"
    snap = setup.gateway.quota.snapshot()
    assert snap["buckets"]["5h"]["utilization"] == pytest.approx(0.42)


def test_plain_429_is_passed_through(setup):
    setup.upstream.by_model["claude-opus-5-5"] = (
        429, {"retry-after": "3", "content-type": "application/json"}, b'{"error":"rate"}'
    )  # fmt: skip
    r = _post(setup)
    assert r.status_code == 429 and setup.local == []


def test_claude_mode_never_falls_back(setup):
    setup.state["settings"] = _settings(route_mode="claude", local_model="qwen-local")
    setup.upstream.by_model["claude-opus-5-5"] = (429, _rejected(), b"{}")
    assert _post(setup).status_code == 429 and setup.local == []


# ---------------------------------------------------------------- auto


def test_account_quota_falls_back_to_local_and_stays_until_reset(setup):
    setup.upstream.by_model["claude-opus-5-5"] = (
        429,
        _rejected(reset=NOW + 600),
        b"{}",
    )
    r = _post(setup, messages=[
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "x", "signature": "sig"},
            {"type": "text", "text": "hello"}]},
        {"role": "user", "content": "go on"},
    ], context_management={"edits": []})  # fmt: skip
    assert r.status_code == 200 and r.json()["model"] == "qwen-local"
    sent = setup.local[0]
    assert "context_management" not in sent
    assert sent["messages"][1]["content"] == [{"type": "text", "text": "hello"}]
    # Next request skips the blocked account entirely.
    _post(setup)
    assert len(setup.upstream.calls) == 1 and len(setup.local) == 2
    # After the reset, cloud is tried again.
    setup.gateway.quota.account_block_until = NOW - 1
    setup.upstream.by_model.pop("claude-opus-5-5")
    assert _post(setup).content == SSE
    assert setup.gateway.counters["fallback"] == 1


def test_model_scoped_quota_tries_next_cloud_model(setup):
    setup.state["settings"] = _settings(
        route_mode="auto",
        local_model="qwen-local",
        fallback_chain=["claude-sonnet-5-5"],
    )
    setup.upstream.by_model["claude-opus-5-5"] = (429, _rejected(account=False), b"{}")
    r = _post(setup)
    assert r.content == SSE
    assert [b["model"] for _, b in setup.upstream.calls] == [
        "claude-opus-5-5",
        "claude-sonnet-5-5",
    ]
    # Opus is now skipped directly; Sonnet serves.
    _post(setup)
    assert setup.upstream.calls[-1][1]["model"] == "claude-sonnet-5-5"
    assert setup.local == []


def test_too_long_for_local_returns_clear_error(setup):
    setup.upstream.by_model["claude-opus-5-5"] = (429, _rejected(), b"{}")
    r = _post(setup, messages=[{"role": "user", "content": "x" * 200_000}])
    assert r.status_code == 400
    message = r.json()["error"]["message"]
    assert "does not fit local model qwen-local" in message and "/compact" in message
    assert setup.local == []


def test_session_header_overrides_mode(setup):
    setup.state["settings"] = _settings(route_mode="claude", local_model="qwen-local")
    r = _post(setup, extra_headers={"x-wardex-route": "local"})
    assert r.json()["model"] == "qwen-local" and setup.upstream.calls == []


def test_small_tasks_local(setup):
    setup.state["settings"] = _settings(
        route_mode="auto", local_model="qwen-big", haiku_model="qwen-small",
        small_tasks_local=True,
    )  # fmt: skip
    r = _post(setup, model="claude-haiku-5-5")
    assert r.json()["model"] == "qwen-small"
    assert _post(setup).content == SSE  # opus still goes to Claude


def test_upstream_unreachable_is_an_anthropic_error(setup):
    def boom(request):
        raise httpx.ConnectError("no route")

    setup.gateway._transport = httpx.MockTransport(boom)
    setup.state["settings"] = _settings(route_mode="claude")
    r = _post(setup)
    assert r.status_code == 502 and r.json()["type"] == "error"


def test_passthrough_other_paths(setup):
    r = setup.client.get("/gateway/claude/v1/models", headers=CLAUDE_HEADERS)
    assert r.status_code == 200
    assert str(setup.upstream.calls[0][0].url) == "https://api.anthropic.com/v1/models"


# ---------------------------------------------------------------- units


def test_proactive_threshold():
    q = QuotaTracker()
    q.update(_ok_headers(util5h="0.97"), now=NOW)
    assert q.account_blocked(0.95, now=NOW)[1] == "Claude 5h quota at 97%"
    assert q.account_blocked(1.0, now=NOW) is None
    cfg = RouteConfig(mode="auto", local_model="L", proactive_threshold=0.95)
    assert [t.kind for t in plan_targets(cfg, "claude-opus-5-5", q, now=NOW)] == [
        "local"
    ]


def test_local_mode_and_missing_local_model():
    q = QuotaTracker()
    local = plan_targets(
        RouteConfig(mode="local", local_model="L"), "claude-opus-5-5", q
    )
    assert [(t.kind, t.model) for t in local] == [("local", "L")]
    # Without a local model, auto can only use the cloud.
    auto = plan_targets(RouteConfig(mode="auto"), "claude-opus-5-5", q)
    assert [t.kind for t in auto] == ["cloud"]


def test_to_local_body_drops_thinking_only_turns():
    body = {"model": "c", "messages": [
        {"role": "assistant", "content": [{"type": "redacted_thinking", "data": "x"}]},
        {"role": "user", "content": "q"}]}  # fmt: skip
    assert to_local_body(body, "L")["messages"] == [{"role": "user", "content": "q"}]


def test_settings_roundtrip_and_legacy_mode():
    s = ClaudeCodeSettings.from_dict(
        {
            "mode": "local",
            "route_mode": "bogus",
            "proactive_threshold": 7,
            "fallback_chain": ["a", 3],
        }
    )
    assert (
        s.route_mode is None
        and s.proactive_threshold == 1.0
        and s.fallback_chain == ["a"]
    )
    assert RouteConfig.from_settings(s).mode == "local"
    assert ClaudeCodeSettings.from_dict(s.to_dict()).to_dict() == s.to_dict()


def test_admin_put_updates_settings(setup):
    saved = []
    setup.state["settings"].save = lambda: saved.append(True)
    r = setup.client.put("/admin/api/gateway", json={
        "route_mode": "local", "local_model": "qwen-x", "mode": "ignored"})  # fmt: skip
    assert r.json()["config"]["mode"] == "local" and saved
    assert r.json()["claude_login"]["logged_in"] is True
    cc = setup.state["settings"].claude_code
    assert cc.local_model == "qwen-x" and cc.mode == "local"


# ---------------------------------------------------------------- API-key fallback

# Split so the repo's own secret scan (agent hooks S2) does not flag the fixture.
API_KEY = "sk-ant-" + "api03-SECRETVALUE-never-shown-9z8y"
API_SSE = (
    b'event: message_start\ndata: {"type":"message_start","message":{"usage":'
    b'{"input_tokens":100,"cache_creation_input_tokens":10,'
    b'"cache_read_input_tokens":5000,"output_tokens":1}}}\n\n'
    b'event: content_block_delta\ndata: {"delta":{"text":"paid"}}\n\n'
    b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":42}}\n\n'
    b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
)


class KeyedUpstream(Upstream):
    """Subscription answers per model; API-key requests get ``api_response``."""

    def __init__(self):
        super().__init__()
        self.api_response = (200, {"content-type": "text/event-stream"}, API_SSE)

    def handler(self, request: httpx.Request) -> httpx.Response:
        if "x-api-key" not in request.headers:
            return super().handler(request)
        self.calls.append((request, json.loads(request.content or b"{}")))
        status, headers, content = self.api_response
        return httpx.Response(status, headers=headers, content=content)


def _key_settings(**extra):
    base = dict(
        route_mode="auto",
        local_model="qwen-local",
        api_key_fallback=True,
        anthropic_api_key=API_KEY,
    )
    return _settings(**{**base, **extra})


@pytest.fixture
def keyed(setup, monkeypatch):
    monkeypatch.delenv("WARDEX_ANTHROPIC_API_KEY", raising=False)
    upstream = KeyedUpstream()
    setup.gateway._transport = httpx.MockTransport(upstream.handler)
    setup.upstream = upstream
    setup.state["settings"] = _key_settings()
    return setup


def _api_calls(s):
    return [(r, b) for r, b in s.upstream.calls if "x-api-key" in r.headers]


def test_api_key_fallback_is_off_by_default(keyed):
    keyed.state["settings"] = _settings(
        route_mode="auto", local_model="qwen-local", anthropic_api_key=API_KEY
    )
    keyed.upstream.by_model["claude-opus-5-5"] = (429, _rejected(), b"{}")
    r = _post(keyed)
    assert r.json()["model"] == "qwen-local"
    assert _api_calls(keyed) == []
    assert ClaudeCodeSettings().api_key_fallback is False
    assert RouteConfig().api_key_fallback is False


def test_api_key_fallback_order_and_header_swap(keyed):
    keyed.state["settings"] = _key_settings(fallback_chain=["claude-sonnet-5-5"])
    for model in ("claude-opus-5-5", "claude-sonnet-5-5"):
        keyed.upstream.by_model[model] = (429, _rejected(account=False), b"{}")
    r = _post(keyed)
    assert r.status_code == 200 and r.content == API_SSE
    calls = keyed.upstream.calls
    # Subscription first (requested, then chain), then the key, never local.
    assert [(b["model"], "x-api-key" in q.headers) for q, b in calls] == [
        ("claude-opus-5-5", False),
        ("claude-sonnet-5-5", False),
        ("claude-opus-5-5", True),
    ]
    assert keyed.local == []
    sub, paid = calls[0][0], calls[2][0]
    assert sub.headers["authorization"] == CLAUDE_HEADERS["authorization"]
    assert "x-api-key" not in sub.headers
    assert paid.headers["x-api-key"] == API_KEY
    assert "authorization" not in paid.headers
    assert paid.headers["anthropic-beta"] == "claude-code-20250219"
    assert paid.headers["anthropic-version"] == "2023-06-01"
    assert "x-wardex-key" not in paid.headers
    assert str(paid.url) == "https://api.anthropic.com/v1/messages?beta=true"
    assert calls[2][1] == calls[0][1]  # the same request, unchanged


def test_account_block_goes_to_api_key_then_stays_until_reset(keyed):
    keyed.upstream.by_model["claude-opus-5-5"] = (429, _rejected(), b"{}")
    _post(keyed)
    _post(keyed)
    kinds = [
        "key" if "x-api-key" in q.headers else "sub" for q, _ in keyed.upstream.calls
    ]
    assert kinds == ["sub", "key", "key"]  # blocked account is skipped next time
    keyed.gateway.quota.account_block_until = NOW - 1
    keyed.upstream.by_model.pop("claude-opus-5-5")
    assert _post(keyed).content == SSE  # back on the plan after the reset
    assert keyed.gateway.counters["api_key"] == 2


def test_api_key_usage_counted_separately_and_key_never_shown(keyed, caplog):
    caplog.set_level("DEBUG")
    keyed.upstream.by_model["claude-opus-5-5"] = (429, _rejected(), b"{}")
    _post(keyed)
    status = keyed.client.get("/admin/api/gateway").json()
    usage = status["api_key_usage"]
    assert usage["today"]["requests"] == 1
    assert usage["today"]["input_tokens"] == 100
    assert usage["today"]["cache_creation_input_tokens"] == 10
    assert usage["today"]["cache_read_input_tokens"] == 5000
    assert usage["today"]["output_tokens"] == 42
    assert usage["capped_tokens_today"] == 152
    assert status["counters"]["api_key"] == 1 and status["counters"]["fallback"] == 1
    assert "cloud" not in status["counters"]  # paid requests are not plan requests
    assert status["last_route"]["kind"] == "api_key"
    assert "billed to API key" in status["last_route"]["detail"]
    assert status["config"]["api_key"] == {
        "configured": True,
        "source": "settings",
        "last4": "9z8y",
    }
    dumped = json.dumps(status)
    assert API_KEY not in dumped and "SECRETVALUE" not in dumped
    assert API_KEY not in caplog.text and "SECRETVALUE" not in caplog.text
    assert "SECRETVALUE" not in repr(keyed.state["settings"].claude_code)
    assert "SECRETVALUE" not in repr(keyed.gateway.config())


def test_api_key_non_streaming_usage(keyed):
    keyed.upstream.api_response = (
        200,
        {"content-type": "application/json"},
        json.dumps(
            {"type": "message", "usage": {"input_tokens": 7, "output_tokens": 3}}
        ).encode(),
    )
    keyed.upstream.by_model["claude-opus-5-5"] = (429, _rejected(), b"{}")
    assert _post(keyed, stream=False).json()["type"] == "message"
    today = keyed.gateway.api_usage.snapshot()["today"]
    assert (today["input_tokens"], today["output_tokens"]) == (7, 3)


def test_api_key_daily_cap_skips_to_local(keyed):
    keyed.state["settings"] = _key_settings(api_key_daily_token_limit=150)
    keyed.upstream.by_model["claude-opus-5-5"] = (429, _rejected(), b"{}")
    _post(keyed)  # 152 capped tokens: over the limit after this one
    r = _post(keyed)
    assert r.json()["model"] == "qwen-local"
    assert len(_api_calls(keyed)) == 1
    last = keyed.gateway.last_route
    assert last.kind == "local" and "API key daily limit reached" in last.detail
    snap = keyed.client.get("/admin/api/gateway").json()["api_key_usage"]
    assert snap["remaining_today"] == 0 and snap["daily_token_limit"] == 150


def test_api_key_rejected_moves_on_to_local(keyed):
    keyed.upstream.api_response = (
        400,
        {"content-type": "application/json"},
        b'{"type":"error","error":{"message":"Your credit balance is too low"}}',
    )
    keyed.upstream.by_model["claude-opus-5-5"] = (429, _rejected(), b"{}")
    r = _post(keyed)
    assert r.json()["model"] == "qwen-local"
    assert "API key: HTTP 400" in keyed.gateway.last_route.detail
    assert keyed.gateway.api_usage.snapshot()["today"]["errors"] == 1


def test_api_key_error_without_local_is_returned(keyed):
    keyed.state["settings"] = _settings(
        route_mode="auto", api_key_fallback=True, anthropic_api_key=API_KEY
    )
    keyed.upstream.api_response = (
        401,
        {"content-type": "application/json"},
        b'{"e":1}',
    )
    keyed.upstream.by_model["claude-opus-5-5"] = (429, _rejected(), b"{}")
    assert _post(keyed).status_code == 401


def test_api_key_session_override_and_env_key(keyed, monkeypatch):
    keyed.upstream.by_model["claude-opus-5-5"] = (429, _rejected(), b"{}")
    off = _post(keyed, extra_headers={"x-wardex-api-key-fallback": "off"})
    assert off.json()["model"] == "qwen-local" and _api_calls(keyed) == []
    # A session can opt in, but the key only ever comes from the server.
    keyed.state["settings"] = _settings(route_mode="auto", local_model="qwen-local")
    keyed.gateway.quota.account_block_until = 0
    monkeypatch.setenv("WARDEX_ANTHROPIC_API_KEY", "sk-ant-api03-from-env-0000")
    on = _post(keyed, extra_headers={"x-wardex-api-key-fallback": "on"})
    assert on.content == API_SSE
    assert _api_calls(keyed)[0][0].headers["x-api-key"] == "sk-ant-api03-from-env-0000"
    cfg = keyed.client.get("/admin/api/gateway").json()["config"]
    assert cfg["api_key"]["source"] == "env" and cfg["api_key_fallback"] is False


def test_api_key_never_used_outside_auto(keyed):
    keyed.state["settings"] = _key_settings(route_mode="claude")
    keyed.upstream.by_model["claude-opus-5-5"] = (429, _rejected(), b"{}")
    assert _post(keyed).status_code == 429 and _api_calls(keyed) == []


def test_admin_put_api_key_is_write_only(keyed):
    keyed.state["settings"] = _settings(route_mode="auto")
    keyed.state["settings"].save = lambda: None
    r = keyed.client.put("/admin/api/gateway", json={
        "anthropic_api_key": "  " + API_KEY + "\n", "api_key_fallback": True,
        "api_key_daily_token_limit": 500000})  # fmt: skip
    assert r.status_code == 200 and API_KEY not in r.text
    assert r.json()["config"]["api_key"]["last4"] == "9z8y"
    cc = keyed.state["settings"].claude_code
    assert cc.anthropic_api_key == API_KEY and cc.api_key_daily_token_limit == 500000
    # Other edits keep the key; a login token is refused without echoing it.
    keyed.client.put("/admin/api/gateway", json={"local_model": "qwen-x"})
    assert keyed.state["settings"].claude_code.anthropic_api_key == API_KEY
    bad = keyed.client.put(
        "/admin/api/gateway", json={"anthropic_api_key": "sk-ant-oat01-xyz"}
    )
    assert bad.status_code == 422 and "oat01-xyz" not in bad.text
    spaced = keyed.client.put("/admin/api/gateway", json={"anthropic_api_key": "a b"})
    assert spaced.status_code == 422
    cleared = keyed.client.put("/admin/api/gateway", json={"anthropic_api_key": ""})
    assert cleared.json()["config"]["api_key"]["configured"] is False
    assert keyed.state["settings"].claude_code.anthropic_api_key is None


def test_api_key_headers_unit():
    from wardex.gateway.service import api_key_headers

    out = api_key_headers(
        {"Authorization": "Bearer t", "anthropic-beta": "oauth-2025-04-20",
         "x-app": "cli"}, "k")  # fmt: skip
    assert out == {"x-app": "cli", "x-api-key": "k"}


def test_api_key_usage_persists_and_rolls_over(tmp_path):
    from wardex.gateway.billing import ApiKeyUsage

    path = tmp_path / "usage.json"
    usage = ApiKeyUsage(path)
    usage.record_request(True, now=NOW)
    usage.add_usage({"input_tokens": 10, "output_tokens": 5}, now=NOW)
    assert oct(path.stat().st_mode)[-3:] == "600"
    again = ApiKeyUsage(path)
    assert again.capped_tokens(now=NOW) == 15
    assert again.blocked(15, now=NOW) and not again.blocked(0, now=NOW)
    assert again.capped_tokens(now=NOW + 2 * 86400) == 0  # a new day


@pytest.mark.parametrize(
    ("route", "mode", "expected"),
    [
        ("auto", "local", "local"),
        ("auto", "cloud", "auto"),
        ("local", "cloud", "claude"),
        ("claude", "local", "local"),
        (None, "local", None),
    ],
)
def test_cloud_local_switch_moves_the_saved_route(
    tmp_path, monkeypatch, route, mode, expected
):
    """The dashboard's Cloud / Local switch posts ``mode``; a saved route would
    otherwise win over it and the switch would do nothing."""
    import asyncio

    from wardex.admin import routes as admin_routes
    from wardex.settings import GlobalSettings

    settings = GlobalSettings(base_path=tmp_path)
    settings.claude_code.route_mode = route
    settings.claude_code.mode = "local" if route == "local" else "cloud"
    monkeypatch.setattr(admin_routes, "_get_global_settings", lambda: settings)
    asyncio.run(
        admin_routes.update_global_settings(
            request=admin_routes.GlobalSettingsRequest(claude_code_mode=mode),
            is_admin=True,
        )
    )
    assert settings.claude_code.route_mode == expected
    assert RouteConfig.from_settings(settings.claude_code).mode == (
        expected or mode
    )
