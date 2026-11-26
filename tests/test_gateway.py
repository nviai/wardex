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

from nmlx.api import gateway_routes
from nmlx.gateway.quota import QuotaTracker
from nmlx.gateway.router import RouteConfig, plan_targets
from nmlx.gateway.service import ClaudeGateway, to_local_body
from nmlx.settings import ClaudeCodeSettings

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
    "x-nmlx-key": "secret",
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
    assert "x-nmlx-key" not in request.headers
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
    r = _post(setup, extra_headers={"x-nmlx-route": "local"})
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
