# SPDX-License-Identifier: Apache-2.0
"""scripts/agent_hooks_e2e: the benchmark installs the same hooks as
``wardex hooks install`` (http + sh/curl shim) and still logs every call."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from wardex.agent_hooks import install
from wardex.agent_hooks.config import HOOK_TOKEN_HEADER, load_hook_token

E2E = Path(__file__).resolve().parents[1] / "scripts" / "agent_hooks_e2e"
sys.path.insert(0, str(E2E))

import bench_hooks  # noqa: E402
import run as e2e_run  # noqa: E402

COMPRESSED = {
    "hookSpecificOutput": {
        "hookEventName": "PostToolUse",
        "updatedToolOutput": {"stdout": "short", "stderr": ""},
    }
}


class _Server(BaseHTTPRequestHandler):
    seen: list = []

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).seen.append(
            {"path": self.path, "token": self.headers.get(HOOK_TOKEN_HEADER),
             "bench": self.headers.get(bench_hooks.LOG_HEADER), "body": body}
        )  # fmt: skip
        reply = json.dumps(COMPRESSED if "post-tool-use" in self.path else {}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    _Server.seen = []
    srv = HTTPServer(("127.0.0.1", 0), _Server)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


@pytest.fixture
def runtime(tmp_path, server, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("WARDEX_HOOKS_DISABLE", raising=False)
    base = tmp_path / "base"
    base.mkdir()
    return bench_hooks.BenchRuntime(
        base_path=base, base_url=server, fail_policy="open",
        curl=install.find_curl(), hooks_dir=tmp_path / "bench" / "hooks",
    )  # fmt: skip


def _handlers(hooks):
    return [h for groups in hooks.values() for g in groups for h in g["hooks"]]


def test_settings_are_the_installed_hooks_routed_through_loggers(runtime):
    proxy = "http://127.0.0.1:9"
    settings = bench_hooks.claude_settings(runtime, proxy)
    token = load_hook_token(runtime.base_path)
    assert token
    real = install.build_hooks("claude", runtime=runtime, token=token)
    hooks = settings["hooks"]
    assert list(hooks) == list(real)
    for event in real:
        assert [g.get("matcher") for g in hooks[event]] == [
            g.get("matcher") for g in real[event]
        ]
    handlers = _handlers(hooks)
    kinds = {h["type"] for h in handlers}
    if runtime.curl:
        assert kinds == {"http", "command"}
    for h in handlers:
        if h["type"] == "http":
            assert h["url"].startswith(proxy + "/v1/hooks/claude/")
            assert h["headers"][HOOK_TOKEN_HEADER] == token
            assert h["headers"][bench_hooks.LOG_HEADER] == "${BENCH_HOOK_LOG}"
            assert set(h["allowedEnvVars"]) == {"WARDEX_HOOKS_DISABLE", "BENCH_HOOK_LOG"}
        else:
            assert h["command"] == sys.executable
            assert h["args"][0].endswith("hook_logger.py")
            assert h["args"][-2:] == ["--agent", "claude"]
            if runtime.curl:
                assert h["args"][1:3] == [str(runtime.shim_path), "hook"]
    # PreToolUse is the only command hook, as install writes it.
    assert hooks["PreToolUse"][0]["matcher"].startswith("Bash|")
    assert hooks["PreToolUse"][0]["hooks"][0]["type"] == "command"
    assert set(hooks) == {"PreToolUse", "PostToolUse"}
    if runtime.curl:
        assert [h for h in handlers if h["type"] == "command"] == [
            hooks["PreToolUse"][0]["hooks"][0]
        ]
    # The shim is written to the bench dir, not the server's <base>/hooks/.
    if runtime.curl:
        assert runtime.shim_path.is_file()
        assert runtime.base_url in runtime.shim_path.read_text()
    assert not (runtime.base_path / "hooks").exists()
    assert not (Path(os.environ["HOME"]) / ".claude").exists()


def test_no_python_command_hooks_left():
    source = (E2E / "run.py").read_text()
    assert '"-m", "wardex.cli"' not in source
    assert 'build_hooks("claude", prefix)' not in source


@pytest.mark.skipif(
    not (shutil.which("sh") and install.find_curl()), reason="needs sh and curl"
)
def test_both_transports_are_logged(runtime, tmp_path):
    log = tmp_path / "hooks.jsonl"
    with bench_hooks.LoggingProxy(runtime.base_url) as proxy:
        hooks = bench_hooks.claude_settings(runtime, proxy.url)["hooks"]
        # A Bash PreToolUse, as Claude Code runs the command hook.
        pre = hooks["PreToolUse"][0]["hooks"][0]
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                   "tool_input": {"command": "git status"}}  # fmt: skip
        env = {**os.environ, "BENCH_HOOK_LOG": str(log)}
        proc = subprocess.run(
            [pre["command"], *pre["args"]], input=json.dumps(payload),
            capture_output=True, text=True, env=env, timeout=30,
        )  # fmt: skip
        assert proc.returncode == 0, proc.stderr
        # A PostToolUse, as Claude Code sends the http hook (headers with
        # ${VAR} filled in from its environment).
        post = hooks["PostToolUse"][0]["hooks"][0]
        headers = {k: v.replace("${BENCH_HOOK_LOG}", str(log)).replace(
            "${WARDEX_HOOKS_DISABLE}", "") for k, v in post["headers"].items()}  # fmt: skip
        body = {"hook_event_name": "PostToolUse", "tool_name": "Bash",
                "tool_input": {"command": "./build.sh"},
                "tool_response": {"stdout": "x" * 5000, "stderr": ""}}  # fmt: skip
        req = urllib.request.Request(
            post["url"], data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", **headers}, method="POST",
        )  # fmt: skip
        with urllib.request.urlopen(req, timeout=10) as resp:
            assert json.loads(resp.read()) == COMPRESSED

    # The server got both, authenticated with the hook token; the bench
    # header never reaches it.
    paths = [s["path"] for s in _Server.seen]
    assert paths == [
        "/v1/hooks/claude/pre-tool-use?transport=command",
        "/v1/hooks/claude/post-tool-use",
    ]
    token = load_hook_token(runtime.base_path)
    assert all(s["token"] == token for s in _Server.seen)
    assert all(s["bench"] is None for s in _Server.seen)

    entries = [json.loads(line) for line in log.read_text().splitlines()]
    assert [(e["transport"], e["event"]) for e in entries] == [
        ("command", "PreToolUse"),
        ("http", "PostToolUse"),
    ]
    assert entries[1]["tool_response_bytes"] > 5000
    summary = e2e_run.analyse_hooks(log)
    assert summary["calls"] == 2 and summary["replaced_output"] == 1
    assert summary["output_bytes_after"] < summary["output_bytes_before"]


def test_proxy_fails_like_a_down_server(tmp_path):
    log = tmp_path / "hooks.jsonl"
    with bench_hooks.LoggingProxy("http://127.0.0.1:9") as proxy:
        req = urllib.request.Request(
            proxy.url + "/v1/hooks/claude/post-tool-use", data=b"{}",
            headers={"Content-Type": "application/json", bench_hooks.LOG_HEADER: str(log)},
            method="POST",
        )  # fmt: skip
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req, timeout=10)
        assert exc.value.code == 502
    (entry,) = [json.loads(line) for line in log.read_text().splitlines()]
    assert entry["exit"] == 502 and entry["transport"] == "http"
