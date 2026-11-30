# SPDX-License-Identifier: Apache-2.0
"""Codex gateway: ChatGPT-login passthrough, quota headers, auto fallback to
local and back, and the `wardex codex --route auto` command line."""

import json
import os
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse

from wardex.api import gateway_routes
from wardex.gateway import cli
from wardex.gateway.codex_quota import CodexQuotaTracker
from wardex.gateway.codex_service import CodexGateway, to_local_responses_body
from wardex.gateway.service import ClaudeGateway
from wardex.settings import ClaudeCodeSettings, IntegrationSettings

NOW = 1_800_000_000
SSE = (
    b'event: response.created\ndata: {"type":"response.created","response":{"id":"r1"}}\n\n'
    b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"hi"}\n\n'
    b'event: response.completed\ndata: {"type":"response.completed","response":{"id":"r1"}}\n\n'
)
# What Codex sends to a custom provider with requires_openai_auth and a
# ChatGPT login (codex-rs: bearer_auth_provider.rs, responses.rs, client.rs).
CODEX_HEADERS = {
    "authorization": "Bearer eyJ.chatgpt-access-token",
    "chatgpt-account-id": "acct-123",
    "originator": "codex_cli_rs",
    "user-agent": "codex_cli_rs/0.172.0 (Mac OS 26.2.0; arm64) iTerm.app",
    "version": "0.172.0",
    "session-id": "sess-1",
    "thread-id": "thread-1",
    "x-client-request-id": "thread-1",
    "x-codex-turn-state": "sticky-route-token",
    "x-codex-window-id": "win-1",
    "x-codex-exclude": "tools",
    "x-wardex-key": "wardex-secret",
    "x-wardex-route": "auto",
    "x-wardex-local-model": "qwen-local",
}


def _quota_headers(primary="42.5", secondary="10", reset=NOW + 3600):
    return {
        "content-type": "text/event-stream",
        "x-codex-active-limit": "codex",
        "x-codex-primary-used-percent": primary,
        "x-codex-primary-window-minutes": "300",
        "x-codex-primary-reset-at": str(reset),
        "x-codex-secondary-used-percent": secondary,
        "x-codex-secondary-window-minutes": "10080",
        "x-codex-secondary-reset-at": str(NOW + 5 * 86400),
        "x-codex-credits-has-credits": "false",
        "x-codex-credits-unlimited": "false",
    }


def _limit_reached(resets_at=NOW + 1800):
    body = {
        "error": {
            "type": "usage_limit_reached",
            "message": "The usage limit has been reached",
            "plan_type": "plus",
            "resets_at": resets_at,
        }
    }
    return (
        429,
        {
            **_quota_headers(primary="100", reset=resets_at),
            "content-type": "application/json",
        },
        (json.dumps(body).encode()),
    )


class Upstream:
    """Scripted Codex backend: one queued answer per call, else 200 + SSE."""

    def __init__(self):
        self.calls = []
        self.queue = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        status, headers, content = (
            self.queue.pop(0) if self.queue else (200, _quota_headers(), SSE)
        )
        return httpx.Response(status, headers=headers, content=content)


def _settings(codex_model=None, threshold=0.95, route_mode=None):
    return SimpleNamespace(
        claude_code=ClaudeCodeSettings(),
        integrations=IntegrationSettings(
            codex_model=codex_model,
            codex_proactive_threshold=threshold,
            codex_route_mode=route_mode,
        ),
        save=lambda: None,
    )


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setattr(time, "time", lambda: NOW)
    upstream = Upstream()
    local_calls = []
    state = {"settings": _settings()}

    async def local(body, request):
        local_calls.append(body)
        return JSONResponse(
            {"object": "response", "model": body["model"], "output": []}
        )

    codex = CodexGateway(
        lambda: state["settings"],
        local_handler=local,
        context_window=lambda model: 32768,
        transport=httpx.MockTransport(upstream.handler),
    )
    claude = ClaudeGateway(lambda: SimpleNamespace(claude_code=ClaudeCodeSettings()))
    monkeypatch.setattr(
        gateway_routes, "_claude_login", lambda: {"installed": True, "logged_in": True}
    )
    app = FastAPI()
    app.include_router(gateway_routes.codex_router)
    app.include_router(gateway_routes.admin_router)
    gateway_routes.set_getters(lambda: claude, lambda: state["settings"], lambda: codex)
    with TestClient(app) as client:
        yield SimpleNamespace(
            client=client, upstream=upstream, local=local_calls, gateway=codex,
            state=state,
        )  # fmt: skip
    gateway_routes.set_getters(None, None)


def _body(**extra):
    return {
        "model": "gpt-5.5-codex",
        "instructions": "You are Codex.",
        "stream": True,
        "store": False,
        "include": ["reasoning.encrypted_content"],
        "input": [
            {"type": "message", "role": "user",
             "content": [{"type": "input_text", "text": "fix it"}]},
            {"type": "reasoning", "id": "rs_1", "encrypted_content": "gAAAA...",
             "summary": [{"type": "summary_text", "text": "Look at main.py"}]},
            {"type": "reasoning", "id": "rs_2", "encrypted_content": "gAAAB...",
             "summary": []},
            {"type": "custom_tool_call", "call_id": "c1", "name": "apply_patch",
             "input": "*** Begin Patch\n*** End Patch"},
            {"type": "custom_tool_call_output", "call_id": "c1", "output": "Done"},
            {"type": "compaction", "encrypted_content": "gAAAC..."},
        ],
        "tools": [
            {"type": "function", "name": "shell", "parameters": {"type": "object"}},
            {"type": "custom", "name": "apply_patch", "description": "Edit files",
             "format": {"type": "grammar", "syntax": "lark", "definition": "start: x"}},
        ],
        **extra,
    }  # fmt: skip


def _post(s, headers=None, **extra):
    raw = json.dumps(_body(**extra)).encode()
    return s.client.post(
        "/gateway/codex/responses",
        content=raw,
        headers={
            "content-type": "application/json",
            **CODEX_HEADERS,
            **(headers or {}),
        },
    ), raw


# ---------------------------------------------------------------- relay


def test_login_headers_and_stream_pass_through_unchanged(setup):
    r, raw = _post(setup, headers={"x-wardex-route": "codex"})
    assert r.status_code == 200 and r.content == SSE
    assert r.headers["content-type"].startswith("text/event-stream")
    request = setup.upstream.calls[0]
    assert str(request.url) == "https://chatgpt.com/backend-api/codex/responses"
    for name, value in CODEX_HEADERS.items():
        if not name.startswith("x-wardex-"):
            assert request.headers[name] == value
    assert not any(k.lower().startswith("x-wardex-") for k in request.headers)
    assert request.headers["accept-encoding"] == "identity"
    assert request.content == raw  # body byte for byte
    assert setup.local == []


def test_streaming_is_relayed_chunk_by_chunk(setup):
    chunks = [SSE[:40], SSE[40:90], SSE[90:]]

    async def stream():
        for c in chunks:
            yield c

    setup.gateway._transport = httpx.MockTransport(
        lambda req: httpx.Response(200, headers=_quota_headers(), content=stream())
    )
    with setup.client.stream(
        "POST", "/gateway/codex/responses", json=_body(), headers=CODEX_HEADERS
    ) as r:
        assert b"".join(r.iter_raw()) == SSE


def test_compressed_body_is_forwarded_as_is(setup):
    import gzip

    raw = gzip.compress(json.dumps(_body()).encode())
    r = setup.client.post(
        "/gateway/codex/responses", content=raw,
        headers={**CODEX_HEADERS, "content-encoding": "gzip",
                 "content-type": "application/json"},
    )  # fmt: skip
    assert r.status_code == 200
    sent = setup.upstream.calls[0]
    assert sent.content == raw and sent.headers["content-encoding"] == "gzip"


def test_passthrough_other_paths(setup):
    r = setup.client.get("/gateway/codex/models?client_version=0.172.0",
                         headers=CODEX_HEADERS)  # fmt: skip
    assert r.status_code == 200
    request = setup.upstream.calls[0]
    assert (
        str(request.url)
        == "https://chatgpt.com/backend-api/codex/models?client_version=0.172.0"
    )
    assert request.headers["chatgpt-account-id"] == "acct-123"


def test_upstream_unreachable_is_an_openai_error(setup):
    def boom(request):
        raise httpx.ConnectError("no route")

    setup.gateway._transport = httpx.MockTransport(boom)
    r, _ = _post(setup)
    assert r.status_code == 502 and "error" in r.json()


# ---------------------------------------------------------------- quota


def test_quota_headers_parsed_and_shown_in_status(setup):
    _post(setup)
    status = setup.client.get("/admin/api/gateway").json()
    quota = status["codex"]["quota"]
    primary = quota["limits"]["codex"]["primary"]
    assert primary["used_percent"] == pytest.approx(42.5)
    assert primary["reset"] == NOW + 3600 and primary["label"] == "5h"
    assert quota["limits"]["codex"]["secondary"]["label"] == "weekly"
    assert quota["credits"] == {"has_credits": False, "unlimited": False}
    assert status["codex"]["last_route"]["kind"] == "cloud"
    # Claude's status is still there, next to it.
    assert "quota" in status and "config" in status
    assert "acct-123" not in json.dumps(status)
    assert "chatgpt-access-token" not in json.dumps(status)


def test_quota_other_limit_families_and_names():
    q = CodexQuotaTracker()
    q.update(
        {
            "x-codex-primary-used-percent": "12",
            "x-codex-limit-name": "Codex",
            "x-codex-rate-limit-reached-type": "primary",
            "x-codex-other-secondary-used-percent": "99",
            "x-codex-credits-balance": "12.50",
        },
        now=NOW,
    )
    snap = q.snapshot(now=NOW)
    assert snap["limits"]["codex"]["primary"]["used_percent"] == 12
    assert snap["limits"]["codex-other"]["secondary"]["used_percent"] == 99
    assert snap["limit_name"] == "Codex" and snap["reached_type"] == "primary"
    assert snap["credits"] == {"balance": "12.50"}


def test_rejection_types_and_reset_sources():
    q = CodexQuotaTracker()
    body = b'{"error":{"type":"insufficient_quota","message":"x"}}'
    r = q.classify_rejection(429, {"retry-after": "60"}, body, now=NOW)
    assert r.until == NOW + 60 and r.reason == "Codex credits or quota exhausted"
    q = CodexQuotaTracker()
    # No resets_at in the body: the window at 100 % gives the reset.
    r = q.classify_rejection(
        429,
        _quota_headers(primary="100", reset=NOW + 900),
        b'{"error":{"type":"usage_limit_reached","plan_type":"pro"}}',
        now=NOW,
    )
    assert r.until == NOW + 900 and q.snapshot(now=NOW)["plan_type"] == "pro"
    assert q.classify_rejection(500, {}, body, now=NOW) is None


def test_plain_429_is_not_exhaustion(setup):
    setup.upstream.queue.append(
        (429, {"retry-after": "2", "content-type": "application/json"},
         b'{"error":{"type":"rate_limit_exceeded","message":"slow down"}}')
    )  # fmt: skip
    r, _ = _post(setup)
    assert r.status_code == 429 and setup.local == []
    assert setup.gateway.quota.blocked(0.95, now=NOW) is None


# ---------------------------------------------------------------- auto


def test_usage_limit_falls_back_to_local_then_returns_after_reset(setup, monkeypatch):
    setup.upstream.queue.append(_limit_reached(resets_at=NOW + 1800))
    r, _ = _post(setup)
    assert r.status_code == 200 and r.json()["model"] == "qwen-local"
    sent = setup.local[0]
    assert sent["model"] == "qwen-local" and "include" not in sent
    items = sent["input"]
    assert all("encrypted_content" not in i for i in items)
    assert [i["type"] for i in items] == [
        "message", "reasoning", "function_call", "function_call_output"
    ]  # the summary-less reasoning item is dropped  # fmt: skip
    assert json.loads(items[2]["arguments"]) == {
        "input": "*** Begin Patch\n*** End Patch"
    }
    patch_tool = sent["tools"][1]
    assert patch_tool["type"] == "function" and patch_tool["name"] == "apply_patch"
    assert patch_tool["parameters"]["required"] == ["input"]
    assert "start: x" in patch_tool["description"]

    # While blocked, the plan is not even tried.
    _post(setup)
    assert len(setup.upstream.calls) == 1 and len(setup.local) == 2
    kinds = [e["kind"] for e in setup.gateway.status()["events"]]
    assert kinds == ["fallback", "local", "local"]
    assert setup.gateway.status()["quota"]["block_reason"] == (
        "ChatGPT Codex usage limit reached"
    )

    # After the reset time, back to the cloud.
    monkeypatch.setattr(time, "time", lambda: NOW + 1801)
    r, _ = _post(setup)
    assert r.content == SSE and len(setup.upstream.calls) == 2
    assert setup.gateway.last_route.kind == "cloud"


def test_proactive_threshold_switches_before_the_block(setup):
    setup.upstream.queue.append((200, _quota_headers(primary="96"), SSE))
    assert _post(setup)[0].content == SSE  # this one still served by the plan
    r, _ = _post(setup)
    assert r.json()["model"] == "qwen-local"
    assert setup.gateway.last_route.detail == "ChatGPT 5h Codex quota at 96%"


def test_codex_route_never_falls_back(setup):
    setup.upstream.queue.append(_limit_reached())
    r, _ = _post(setup, headers={"x-wardex-route": "codex"})
    assert r.status_code == 429 and b"usage_limit_reached" in r.content
    assert setup.local == []


def test_without_local_model_the_limit_error_is_returned(setup):
    setup.upstream.queue.append(_limit_reached())
    headers = {k: v for k, v in CODEX_HEADERS.items() if k != "x-wardex-local-model"}
    r = setup.client.post("/gateway/codex/responses", json=_body(), headers=headers)
    assert r.status_code == 429 and setup.local == []


def test_server_default_local_model(setup):
    setup.state["settings"] = _settings(codex_model="qwen-default")
    setup.upstream.queue.append(_limit_reached())
    headers = {k: v for k, v in CODEX_HEADERS.items() if k != "x-wardex-local-model"}
    r = setup.client.post("/gateway/codex/responses", json=_body(), headers=headers)
    assert r.json()["model"] == "qwen-default"


def test_too_long_for_local_returns_clear_error(setup):
    setup.upstream.queue.append(_limit_reached())
    big = _body()
    big["input"][0]["content"][0]["text"] = "x" * 200_000
    r = setup.client.post("/gateway/codex/responses", json=big, headers=CODEX_HEADERS)
    assert r.status_code == 400 and "/compact" in r.json()["error"]["message"]
    assert setup.local == []


def test_to_local_body_keeps_plain_requests():
    body = {"model": "gpt-5.5", "input": "hi", "include": ["x"], "tools": []}
    assert to_local_responses_body(body, "L") == {**body, "model": "L"}


# ---------------------------------------------------------------- cli


def test_codex_auto_argv(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    settings = SimpleNamespace(
        auth=SimpleNamespace(api_key="wardex-secret"),
        integrations=IntegrationSettings(codex_model="qwen-default"),
    )
    monkeypatch.setattr(cli, "_settings", lambda: settings)
    monkeypatch.setattr(cli, "_base_url", lambda s: "http://127.0.0.1:8000")
    monkeypatch.setattr(cli, "server_healthy", lambda base: True)
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(cli, "codex_version", lambda binary: "0.172.0")
    captured = {}
    monkeypatch.setattr(
        os, "execvpe",
        lambda binary, argv, env: captured.update(binary=binary, argv=argv, env=env),
    )  # fmt: skip
    args = SimpleNamespace(route="auto", local_model="qwen-x")
    assert cli.codex_command(args, ["exec", "hi"]) == 0
    p = "model_providers.wardex_gateway"
    assert captured["argv"] == [
        "/bin/codex",
        "-c", 'model_provider="wardex_gateway"',
        "-c", f'{p}.name="Wardex gateway"',
        "-c", f'{p}.base_url="http://127.0.0.1:8000/gateway/codex"',
        "-c", f'{p}.wire_api="responses"',
        "-c", f"{p}.requires_openai_auth=true",
        "-c", f'{p}.http_headers.X-Wardex-Route="auto"',
        "-c", f'{p}.http_headers.version="0.172.0"',
        "-c", f'{p}.http_headers.X-Wardex-Local-Model="qwen-x"',
        "-c", f'{p}.env_http_headers.X-Wardex-Key="WARDEX_GATEWAY_KEY"',
        "exec", "hi",
    ]  # fmt: skip
    # The key travels in the child env, never on the command line.
    assert captured["env"]["WARDEX_GATEWAY_KEY"] == "wardex-secret"
    assert not any("wardex-secret" in a for a in captured["argv"])
    assert not (tmp_path / ".codex").exists()  # nothing written to Codex config


def test_codex_direct_route_unchanged(monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/bin/{name}")
    captured = {}
    monkeypatch.setattr(os, "execvp", lambda b, argv: captured.update(argv=argv))
    assert (
        cli.codex_command(SimpleNamespace(route="codex", local_model=None), ["x"]) == 0
    )
    assert captured["argv"] == ["/bin/codex", "x"]


def test_status_shows_codex_quota(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    q = CodexQuotaTracker()
    q.update(_quota_headers(primary="42"), now=NOW)
    gateway = {
        "config": {"mode": "claude", "fallback_chain": [], "local_model": None},
        "quota": {"buckets": {}},
        "codex": {
            "quota": q.snapshot(now=NOW),
            "last_route": {"kind": "local", "model": "qwen", "detail": "limit"},
            "counters": {"local": 2, "fallback": 1},
        },
    }
    monkeypatch.setattr(cli, "server_healthy", lambda base: True)
    monkeypatch.setattr(cli, "_get_json", lambda url, key, timeout=5.0: gateway)
    monkeypatch.setattr(cli, "claude_auth_status", lambda: None)
    assert cli.status_command(SimpleNamespace(json=False)) == 0
    out = capsys.readouterr().out
    line = next(ln for ln in out.splitlines() if ln.startswith("Codex quota"))
    assert "5h 42%" in line and "weekly 10%" in line
    assert "Codex route   local qwen (limit)" in out
    assert "fallback 1, local 2" in out


def test_local_body_is_accepted_by_the_responses_endpoint_models():
    from wardex.api.responses_models import ResponsesRequest
    from wardex.api.responses_utils import (
        convert_responses_input_to_messages,
        convert_responses_tools,
    )

    request = ResponsesRequest(**to_local_responses_body(_body(), "qwen-local"))
    messages = convert_responses_input_to_messages(request.input, request.instructions)
    calls = [m for m in messages if m.get("tool_calls")]
    assert calls and calls[0]["tool_calls"][0]["function"]["name"] == "apply_patch"
    assert any(m.get("role") == "tool" for m in messages)
    names = [t["function"]["name"] for t in convert_responses_tools(request.tools)]
    assert names == ["shell", "apply_patch"]


# ---------------------------------------------------------------- local answer


def _sse(*events):
    return b"".join(
        f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events
    )


LOCAL_CALL = {
    "type": "function_call", "id": "fc_1", "call_id": "call_1",
    "name": "apply_patch", "arguments": "", "status": "in_progress",
}  # fmt: skip
LOCAL_DONE = {
    **LOCAL_CALL, "status": "completed",
    "arguments": json.dumps({"input": "*** Begin Patch\n*** End Patch"}),
}  # fmt: skip
SHELL_DONE = {"type": "function_call", "id": "fc_2", "call_id": "call_2",
              "name": "shell", "arguments": '{"command":["ls"]}'}  # fmt: skip


def test_local_freeform_calls_go_back_as_custom_tool_calls(setup):
    from starlette.responses import StreamingResponse

    stream = _sse(
        {"type": "response.created", "response": {"id": "r", "output": []}},
        {"type": "response.output_item.added", "output_index": 0, "item": LOCAL_CALL},
        {"type": "response.function_call_arguments.delta", "item_id": "fc_1",
         "delta": LOCAL_DONE["arguments"]},
        {"type": "response.function_call_arguments.done", "item_id": "fc_1",
         "arguments": LOCAL_DONE["arguments"]},
        {"type": "response.output_item.done", "output_index": 0, "item": LOCAL_DONE},
        {"type": "response.output_item.done", "output_index": 1, "item": SHELL_DONE},
        {"type": "response.function_call_arguments.done", "item_id": "fc_2",
         "arguments": SHELL_DONE["arguments"]},
        {"type": "response.completed",
         "response": {"id": "r", "output": [LOCAL_DONE, SHELL_DONE]}},
    )  # fmt: skip

    async def local(body, request):
        async def chunks():
            for i in range(0, len(stream), 37):  # split mid-event
                yield stream[i : i + 37]

        return StreamingResponse(chunks(), media_type="text/event-stream")

    setup.gateway._local_handler = local
    r, _ = _post(setup, headers={"x-wardex-route": "local"})
    events = [
        json.loads(line[6:])
        for line in r.content.decode().splitlines()
        if line.startswith("data: ")
    ]
    kinds = [e["type"] for e in events]
    assert "response.function_call_arguments.delta" not in kinds
    added, done = events[1]["item"], events[2]["item"]
    assert added == {"type": "custom_tool_call", "id": "fc_1", "call_id": "call_1",
                     "name": "apply_patch", "input": "", "status": "in_progress"}  # fmt: skip
    assert done["type"] == "custom_tool_call"
    assert done["input"] == "*** Begin Patch\n*** End Patch"
    # Ordinary function tools are untouched, including their argument events.
    assert events[3]["item"] == SHELL_DONE
    assert events[4]["type"] == "response.function_call_arguments.done"
    final = events[-1]["response"]["output"]
    assert [i["type"] for i in final] == ["custom_tool_call", "function_call"]


def test_local_non_streaming_answer_is_rewritten_too(setup):
    from starlette.responses import StreamingResponse

    async def local(body, request):
        if body.get("stream"):

            async def chunks():
                yield b" \n"  # keepalive before the JSON body
                yield json.dumps({"id": "r", "output": [LOCAL_DONE]}).encode()

            return StreamingResponse(chunks(), media_type="application/json")
        return JSONResponse({"id": "r", "output": [LOCAL_DONE]})

    setup.gateway._local_handler = local
    for stream in (False, True):
        r, _ = _post(setup, headers={"x-wardex-route": "local"}, stream=stream)
        item = json.loads(r.content)["output"][0]
        assert item["type"] == "custom_tool_call" and item["input"].startswith("***")


def test_codex_version_header_only_when_known():
    args = cli.codex_gateway_overrides("http://h", codex_version=None)
    assert not any(".version=" in a for a in args)
    assert 'model_providers.wardex_gateway.http_headers.version="0.172.0"' in (
        cli.codex_gateway_overrides("http://h", codex_version="0.172.0")
    )


# ---------------------------------------------------------------- app settings


def test_codex_admin_status_has_config_login_and_last_fallback(setup, monkeypatch):
    monkeypatch.setattr(
        gateway_routes, "_codex_login", lambda: {"installed": True, "logged_in": False}
    )
    setup.upstream.queue.append(_limit_reached())
    _post(setup)
    status = setup.client.get("/admin/api/gateway/codex").json()
    assert status["config"]["mode"] == "codex"  # no default route set
    assert status["config"]["proactive_threshold"] == 0.95
    assert status["codex_login"] == {"installed": True, "logged_in": False}
    assert status["last_fallback"]["model"] == "qwen-local"  # fallback, then local
    assert status["last_fallback"]["detail"] == "ChatGPT Codex usage limit reached"
    assert status["last_route"]["kind"] == "local"
    # The combined status carries the same object.
    combined = setup.client.get("/admin/api/gateway").json()["codex"]
    assert combined["codex_login"]["logged_in"] is False


def test_codex_login_hint_reads_only_the_file_presence(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    assert gateway_routes._codex_login() == {"installed": False, "logged_in": False}
    (tmp_path / "auth.json").write_text("{}")
    assert gateway_routes._codex_login()["logged_in"] is True


def test_local_mode_is_not_a_fallback(setup):
    _post(setup, headers={"x-wardex-route": "local"})
    assert setup.gateway.last_route.kind == "local"
    assert setup.gateway.last_fallback is None


def test_codex_put_updates_integrations(setup):
    saved = []
    setup.state["settings"].save = lambda: saved.append(True)
    r = setup.client.put(
        "/admin/api/gateway/codex",
        json={"route_mode": "auto", "local_model": "qwen-x",
              "proactive_threshold": 0.9, "ignored": 1},
    )  # fmt: skip
    assert r.status_code == 200 and saved
    config = r.json()["config"]
    assert config["mode"] == "auto" and config["local_model"] == "qwen-x"
    assert config["proactive_threshold"] == 0.9
    integrations = setup.state["settings"].integrations
    assert integrations.codex_route_mode == "auto"
    assert integrations.codex_model == "qwen-x"
    # Clamped, cleared, rejected.
    r = setup.client.put(
        "/admin/api/gateway/codex", json={"proactive_threshold": 0.1, "local_model": ""}
    )
    assert r.json()["config"]["proactive_threshold"] == 0.5
    assert r.json()["config"]["local_model"] is None
    bad = ({"route_mode": "x"}, {"proactive_threshold": True}, {"local_model": 3}, [])
    for body in bad:
        assert (
            setup.client.put("/admin/api/gateway/codex", json=body).status_code == 422
        )


def test_default_route_applies_without_the_header(setup):
    setup.state["settings"] = _settings(codex_model="qwen-default", route_mode="local")
    headers = {k: v for k, v in CODEX_HEADERS.items() if k != "x-wardex-route"}
    r = setup.client.post("/gateway/codex/responses", json=_body(), headers=headers)
    assert r.json()["model"] == "qwen-local" and setup.upstream.calls == []
    # The session's own header still wins.
    r, _ = _post(setup, headers={"x-wardex-route": "codex"})
    assert r.content == SSE


def test_codex_threshold_is_its_own_setting(setup):
    setup.state["settings"] = _settings(threshold=0.4)
    _post(setup)  # 42.5 % used: past the 40 % threshold
    r, _ = _post(setup)
    assert r.json()["model"] == "qwen-local"


def test_integration_settings_validate_codex_fields():
    s = IntegrationSettings.from_dict(
        {"codex_route_mode": "chatgpt", "codex_proactive_threshold": 2}
    )
    assert s.codex_route_mode is None and s.codex_proactive_threshold == 1.0
    s = IntegrationSettings.from_dict({"codex_route_mode": "auto"})
    assert s.codex_route_mode == "auto" and s.codex_proactive_threshold == 0.95
    assert IntegrationSettings.from_dict(s.to_dict()) == s


def test_codex_command_uses_the_default_route(monkeypatch):
    settings = SimpleNamespace(
        integrations=IntegrationSettings(codex_route_mode="codex")
    )
    monkeypatch.setattr(cli, "_settings", lambda: settings)
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/bin/{name}")
    captured = {}
    monkeypatch.setattr(os, "execvp", lambda b, argv: captured.update(argv=argv))
    assert cli.codex_command(SimpleNamespace(route=None, local_model=None), ["x"]) == 0
    assert captured["argv"] == ["/bin/codex", "x"]
