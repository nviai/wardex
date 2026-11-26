# SPDX-License-Identifier: Apache-2.0
"""Agent hooks: rules, modes, metrics, HTTP route and CLI shim."""

import io
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from nmlx.agent_hooks import AgentHooksService, AgentHooksSettings, rules
from nmlx.agent_hooks.cli import claude_config, codex_config, run_hook
from nmlx.agent_hooks.config import (
    FEATURE_DEFAULTS,
    load_hooks_settings,
    save_hooks_settings,
)
from nmlx.agent_hooks.dispatcher import Dispatcher
from nmlx.agent_hooks.metrics import HookMetrics
from nmlx.api import hooks_routes


def _settings(**modes):
    data = {"enabled": True, "features": {k: {"mode": v} for k, v in modes.items()}}
    return AgentHooksSettings.from_dict(data)


def _bash_pre(command, **extra):
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": command, "description": "x"},
        **extra,
    }


def _noisy_output(lines=600, failing=True):
    out = ["\x1b[32m✓\x1b[0m collecting ⠋\r⠙\r⠹ done"]
    out += [f"PASSED tests/test_mod.py::test_case_{i}" for i in range(lines)]
    out += ["warning: deprecated API in lib/x.py:55"] * 5
    if failing:
        out.insert(
            300, "FAILED tests/test_mod.py::test_status - AssertionError: 200 != 409"
        )
    out.append("=== 1 failed, 599 passed in 3.2s ===")
    return "\n".join(out)


# --------------------------------------------------------------------- rules


class TestCommandRewrite:
    @pytest.mark.parametrize(
        ("command", "expected"),
        [
            ("git status", "git status --short --branch"),
            ("git log", "git log --oneline --decorate -n 30"),
            ("git push origin main", "git push --quiet origin main"),
            ("pytest tests/test_x.py", "pytest -q tests/test_x.py"),
            ("python -m pytest -k foo", "python -m pytest -q -k foo"),
            ("cargo test", "cargo test --quiet"),
            ("npm install", "npm install --no-audit --no-fund --no-progress"),
            ("pip install requests", "pip install -q requests"),
        ],
    )
    def test_rewrites(self, command, expected):
        assert rules.rewrite_command(command)[0] == expected

    @pytest.mark.parametrize(
        "command",
        [
            "git status | head",
            "git status && ls",
            "pytest -v tests",
            "pytest -q",
            "git log -p",
            "git status --short",
            "FOO=1 pytest",
            "echo $(git status)",
            "ls *.py",
        ],
    )
    def test_leaves_alone(self, command):
        assert rules.rewrite_command(command) is None


class TestCompression:
    config = FEATURE_DEFAULTS["output_compress"]

    def test_below_threshold_untouched(self):
        resp = {
            "stdout": "ok\n" * 10,
            "stderr": "",
            "interrupted": False,
            "isImage": False,
        }
        assert rules.compress_bash_output(resp, "pytest", self.config) is None

    def test_keeps_errors_and_tail(self):
        resp = {
            "stdout": _noisy_output(),
            "stderr": "",
            "interrupted": False,
            "isImage": False,
        }
        result = rules.compress_bash_output(resp, "pytest", self.config)
        assert result is not None
        assert result.tokens_after < result.tokens_before * 0.5
        assert "FAILED tests/test_mod.py::test_status" in result.stdout
        assert "1 failed, 599 passed" in result.stdout
        assert "\x1b[" not in result.stdout and "\r" not in result.stdout
        assert "(×5)" in result.stdout
        assert "lines omitted" in result.stdout

    @pytest.mark.parametrize(
        "command", ["cat big.log", "git diff", "git log -p", "rg foo"]
    )
    def test_content_commands_untouched(self, command):
        resp = {"stdout": _noisy_output(), "stderr": "", "isImage": False}
        assert rules.compress_bash_output(resp, command, self.config) is None

    def test_python_dash_m_is_a_log(self):
        assert not rules.is_content_command("python -m pytest tests")
        assert rules.is_content_command("python script.py")

    @pytest.mark.parametrize(
        "command",
        [
            # Seen in the end-to-end benchmark: Opus reading files in a loop.
            'for f in pyproject.toml scripts/*.sh src/*.py; do echo "=== $f"; cat -n "$f"; done',
            'cd /repo; for f in a b; do echo "== $f"; cat "$f"; done; echo ==',
            "cd repo && git diff HEAD~1",
            "VAR=1 head -200 big.log",
            "ls; cat README.md",
        ],
    )
    def test_content_anywhere_in_a_compound_command(self, command):
        assert rules.is_content_command(command)
        resp = {"stdout": _noisy_output(), "stderr": "", "isImage": False}
        assert rules.compress_bash_output(resp, command, self.config) is None

    @pytest.mark.parametrize(
        "command",
        [
            "./scripts/build.sh 2>&1",
            './scripts/build.sh 2>&1; echo "EXIT=$?"',
            "cd repo && make all",
            "npm run build && echo done",
            "cargo build --release; printf 'ok\\n'",
        ],
    )
    def test_logs_with_decorations_still_compress(self, command):
        assert not rules.is_content_command(command)


class TestReadGuard:
    config = FEATURE_DEFAULTS["read_guard"]

    def test_large_lockfile_denied(self, tmp_path):
        lock = tmp_path / "package-lock.json"
        lock.write_text("x" * 40000)
        decision = rules.check_read({"file_path": str(lock)}, self.config)
        assert decision.action == "deny" and "lockfile" in decision.reason

    def test_small_lockfile_allowed(self, tmp_path):
        lock = tmp_path / "uv.lock"
        lock.write_text("x" * 100)
        assert rules.check_read({"file_path": str(lock)}, self.config) is None

    def test_oversized_source_limited(self, tmp_path):
        src = tmp_path / "big.py"
        src.write_text(("y = 1\n") * 20000)  # ~120 KB ≈ 30K tokens
        config = {**self.config, "action": "add_limit"}
        # A plain Read is already capped by Claude Code: nothing to do.
        assert rules.check_read({"file_path": str(src)}, config) is None
        decision = rules.check_read(
            {"file_path": str(src), "allow_large": True}, config
        )
        assert decision.action == "add_limit" and decision.limit >= 100
        assert rules.check_read({"file_path": str(src), "limit": 50}, config) is None

    def test_lockfile_cost_is_capped_at_read_limit(self, tmp_path):
        lock = tmp_path / "yarn.lock"
        lock.write_text("x" * 400000)  # ~100K tokens, Read would return 25K
        decision = rules.check_read({"file_path": str(lock)}, self.config)
        assert decision.tokens == rules.READ_TOOL_CAP_TOKENS


# ----------------------------------------------------------------- dispatcher


class TestDispatcher:
    def test_disabled_does_nothing(self, tmp_path):
        result = Dispatcher(tmp_path).dispatch(
            "claude_code", "PreToolUse", _bash_pre("git status"), AgentHooksSettings()
        )
        assert result.response == {} and result.records == []

    def test_shadow_records_but_returns_empty(self, tmp_path):
        result = Dispatcher(tmp_path).dispatch(
            "claude_code", "PreToolUse", _bash_pre("git status"),
            _settings(cmd_rewrite="shadow"), transport="command",
        )  # fmt: skip
        assert result.response == {}
        assert [r.decision for r in result.records if r.feature == "cmd_rewrite"] == [
            "rewrite"
        ]

    def test_on_rewrites(self, tmp_path):
        result = Dispatcher(tmp_path).dispatch(
            "claude_code", "PreToolUse", _bash_pre("git status"),
            _settings(cmd_rewrite="on"), transport="command",
        )  # fmt: skip
        updated = result.response["hookSpecificOutput"]["updatedInput"]
        assert updated == {"command": "git status --short --branch", "description": "x"}

    def test_http_rewrite_skipped_in_auto_mode(self, tmp_path):
        result = Dispatcher(tmp_path).dispatch(
            "claude_code", "PreToolUse",
            _bash_pre("git status", permission_mode="auto"),
            _settings(cmd_rewrite="on"), transport="http",
        )  # fmt: skip
        assert result.response == {}
        assert [r.decision for r in result.records if r.feature == "cmd_rewrite"] == [
            "skip_auto"
        ]

    def test_codex_argv_command(self, tmp_path):
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": ["bash", "-lc", "git status"]},
        }
        result = Dispatcher(tmp_path).dispatch(
            "codex",
            "PreToolUse",
            payload,
            _settings(cmd_rewrite="on"),
            transport="command",
        )
        assert result.response["hookSpecificOutput"]["updatedInput"]["command"] == [
            "bash", "-lc", "git status --short --branch",
        ]  # fmt: skip

    def test_compress_on_writes_raw_and_replaces(self, tmp_path):
        payload = {
            "hook_event_name": "PostToolUse", "tool_name": "Bash",
            "session_id": "s1", "tool_use_id": "toolu_1",
            "tool_input": {"command": "pytest"},
            "tool_response": {"stdout": _noisy_output(), "stderr": "", "interrupted": False, "isImage": False},
        }  # fmt: skip
        result = Dispatcher(tmp_path).dispatch(
            "claude_code", "PostToolUse", payload, _settings(output_compress="on")
        )
        out = result.response["hookSpecificOutput"]["updatedToolOutput"]
        assert set(out) == {"stdout", "stderr", "interrupted", "isImage"}
        raw = tmp_path / "s1" / "toolu_1.log"
        assert raw.read_text().startswith("\x1b[32m✓")
        assert str(raw) in out["stdout"]
        # Reading the raw file back is counted, not blocked.
        reread = Dispatcher(tmp_path).dispatch(
            "claude_code", "PreToolUse",
            {"tool_name": "Read", "tool_input": {"file_path": str(raw)}},
            _settings(output_compress="on", read_guard="on"),
        )  # fmt: skip
        assert reread.response == {} and reread.records[0].decision == "raw_open"

    def test_codex_compression_is_measured_only(self, tmp_path):
        payload = {
            "tool_name": "Bash", "tool_input": {"command": "pytest"},
            "tool_response": {"stdout": _noisy_output(), "stderr": ""},
        }  # fmt: skip
        result = Dispatcher(tmp_path).dispatch(
            "codex", "PostToolUse", payload, _settings(output_compress="on")
        )
        assert result.response == {} and result.records[0].mode == "shadow"

    def test_project_override(self, tmp_path):
        settings = AgentHooksSettings.from_dict(
            {
                "enabled": True,
                "features": {"cmd_rewrite": {"mode": "on"}},
                "projects": [
                    {
                        "path": str(tmp_path),
                        "features": {"cmd_rewrite": {"mode": "off"}},
                    }
                ],
            }
        )
        inside = _bash_pre("git status", cwd=str(tmp_path / "sub"))
        outside = _bash_pre("git status", cwd="/")
        d = Dispatcher(tmp_path)
        inside_records = d.dispatch(
            "claude_code", "PreToolUse", inside, settings, transport="command"
        ).records
        assert [r for r in inside_records if r.feature == "cmd_rewrite"] == []
        assert d.dispatch(
            "claude_code", "PreToolUse", outside, settings, transport="command"
        ).response

    def test_model_switch_confirm(self, tmp_path):
        payload = {
            "hook_event_name": "PreModelSwitch", "from_model": "opus", "to_model": "sonnet",
            "context_tokens": 182340, "prompt_cache_warm": True, "cache_ttl": "1h",
        }  # fmt: skip
        result = Dispatcher(tmp_path).dispatch(
            "claude_code", "PreModelSwitch", payload, _settings(model_switch_guard="on")
        )
        out = result.response["hookSpecificOutput"]
        assert (
            out["permissionDecision"] == "ask"
            and "182,340" in out["permissionDecisionReason"]
        )
        cold = {**payload, "prompt_cache_warm": False}
        assert (
            Dispatcher(tmp_path)
            .dispatch(
                "claude_code",
                "PreModelSwitch",
                cold,
                _settings(model_switch_guard="on"),
            )
            .response
            == {}
        )

    def test_resume_notice(self, tmp_path):
        payload = {
            "hook_event_name": "SessionStart", "source": "resume", "context_tokens": 182340,
            "prompt_cache_likely_expired": True, "estimated_cache_write_usd": 1.1396,
        }  # fmt: skip
        result = Dispatcher(tmp_path).dispatch(
            "claude_code", "SessionStart", payload, _settings(resume_cache_notice="on")
        )
        assert "$1.14" in result.response["systemMessage"]
        assert "hookSpecificOutput" not in result.response  # never touches context


# -------------------------------------------------------------- settings/metrics


def test_settings_roundtrip_and_validation():
    data = {
        "enabled": "true",
        "fail_policy": "nope",
        "features": {
            "cmd_rewrite": {"mode": "loud"},
            "read_guard": {"mode": "on", "action": "add_limit"},
        },
    }
    s = AgentHooksSettings.from_dict(data)
    assert s.enabled is True and s.fail_policy == "open"
    assert s.feature("cmd_rewrite")["mode"] == "shadow"
    assert s.feature("read_guard")["action"] == "add_limit"
    assert AgentHooksSettings.from_dict(s.to_dict()).to_dict() == s.to_dict()


def test_hooks_settings_file_roundtrip(tmp_path):
    assert load_hooks_settings(tmp_path).enabled is False  # missing file
    settings = AgentHooksSettings.from_dict({"enabled": True})
    path = save_hooks_settings(tmp_path, settings)
    assert path.name == "agent_hooks.json" and oct(path.stat().st_mode)[-3:] == "600"
    assert load_hooks_settings(tmp_path).enabled is True
    path.write_text("{not json")
    assert load_hooks_settings(tmp_path).enabled is False


def test_cli_set_writes_hooks_file_not_settings_json(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from nmlx.agent_hooks.cli import hooks_command

    monkeypatch.setenv("NMLX_BASE_PATH", str(tmp_path))
    args = SimpleNamespace(hooks_action="set", target="master", value="on")
    assert hooks_command(args) == 0
    args = SimpleNamespace(hooks_action="set", target="read_guard", value="on")
    assert hooks_command(args) == 0
    saved = load_hooks_settings(tmp_path)
    assert saved.enabled and saved.feature("read_guard")["mode"] == "on"
    assert not (tmp_path / "settings.json").exists()
    bad = SimpleNamespace(hooks_action="set", target="read_guard", value="loud")
    assert hooks_command(bad) == 1


def test_metrics_summary(tmp_path):
    m = HookMetrics(tmp_path / "hooks.sqlite3")
    m.record(feature="output_compress", agent="claude_code", mode="on", decision="compress",
             tokens_before=1000, tokens_after=200, latency_ms=2.0)  # fmt: skip
    m.record(
        feature="output_compress",
        agent="claude_code",
        mode="on",
        decision="pass",
        latency_ms=1.0,
    )
    m.record(
        feature="output_compress", agent="claude_code", mode="on", decision="raw_open"
    )
    f = m.summary()["features"]["output_compress"]
    assert f["events"] == 3 and f["applied"] == 1
    assert f["tokens_saved"] == 800 and f["saved_ratio"] == pytest.approx(0.8)
    assert f["decisions"]["raw_open"] == 1
    m.close()


# --------------------------------------------------------------- HTTP / CLI


@pytest.fixture
def service(tmp_path):
    (tmp_path / "agent_hooks.json").write_text(
        json.dumps({"enabled": True, "features": {"cmd_rewrite": {"mode": "on"}}})
    )
    svc = AgentHooksService(tmp_path)
    yield svc
    svc.close()


@pytest.fixture
def client(service):
    app = FastAPI()
    app.include_router(hooks_routes.router)
    hooks_routes.set_service_getter(lambda: service)
    with TestClient(app) as c:
        yield c
    hooks_routes.set_service_getter(None)


def test_route_and_live_settings_reload(client, service, tmp_path):
    r = client.post(
        "/v1/hooks/claude/pre-tool-use?transport=command", json=_bash_pre("git status")
    )
    assert r.json()["hookSpecificOutput"]["updatedInput"]["command"].endswith(
        "--branch"
    )
    # Flip the switch in agent_hooks.json: the next call sees it, no restart.
    import os
    import time

    (tmp_path / "agent_hooks.json").write_text(json.dumps({"enabled": False}))
    os.utime(tmp_path / "agent_hooks.json", (time.time() + 5, time.time() + 5))
    assert (
        client.post(
            "/v1/hooks/claude/pre-tool-use", json=_bash_pre("git status")
        ).json()
        == {}
    )
    stats = client.get("/v1/hooks/stats").json()
    assert stats["enabled"] is False
    assert stats["features"]["cmd_rewrite"]["decisions"]["rewrite"] == 1


def test_route_rejects_unknown_and_tolerates_garbage(client):
    assert client.post("/v1/hooks/cursor/pre-tool-use", json={}).status_code == 404
    assert client.post("/v1/hooks/claude/pre-tool-use", content=b"[1,2]",
                       headers={"content-type": "application/json"}).json() == {}  # fmt: skip


class _StubHandler(BaseHTTPRequestHandler):
    reply = b'{"hookSpecificOutput": {"hookEventName": "PreToolUse"}}'
    seen: list = []

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.seen.append(
            (self.path, json.loads(body), self.headers.get("Authorization"))
        )
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(self.reply)

    def log_message(self, *args):
        pass


@pytest.fixture
def stub_server():
    server = HTTPServer(("127.0.0.1", 0), _StubHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _StubHandler.seen = []
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def test_cli_shim_forwards(stub_server, tmp_path, monkeypatch):
    monkeypatch.setenv("NMLX_BASE_PATH", str(tmp_path))
    out = io.StringIO()
    code = run_hook("pre-tool-use", "codex", url=stub_server, api_key="k",
                    stdin=io.StringIO(json.dumps(_bash_pre("ls"))), stdout=out)  # fmt: skip
    assert code == 0 and json.loads(out.getvalue())["hookSpecificOutput"]
    path, body, auth = _StubHandler.seen[0]
    assert path == "/v1/hooks/codex/pre-tool-use?transport=command"
    assert body["tool_input"]["command"] == "ls" and auth == "Bearer k"


def test_cli_shim_failure_policy(tmp_path, monkeypatch):
    monkeypatch.setenv("NMLX_BASE_PATH", str(tmp_path))
    dead = "http://127.0.0.1:9"
    payload = json.dumps(_bash_pre("ls"))
    assert (
        run_hook(
            "pre-tool-use", "codex", url=dead, timeout=1, stdin=io.StringIO(payload)
        )
        == 0
    )
    (tmp_path / "agent_hooks.json").write_text(json.dumps({"fail_policy": "closed"}))
    err = io.StringIO()
    assert run_hook("pre-tool-use", "codex", url=dead, timeout=1,
                    stdin=io.StringIO(payload), stderr=err) == 2  # fmt: skip
    assert "fail closed" in err.getvalue()
    monkeypatch.setenv("NMLX_HOOKS_DISABLE", "1")
    assert (
        run_hook(
            "pre-tool-use", "codex", url=dead, stdin=io.StringIO(payload), stderr=err
        )
        == 0
    )


def test_generated_configs():
    claude = claude_config("http://127.0.0.1:8000", "nmlx")["hooks"]
    bash_pre = claude["PreToolUse"][0]
    assert bash_pre["matcher"] == "Bash" and bash_pre["hooks"][0]["type"] == "command"
    assert claude["PostToolUse"][0]["hooks"][0]["type"] == "http"
    assert set(claude) == {
        "PreToolUse",
        "PostToolUse",
        "SessionStart",
        "PreModelSwitch",
    }
    codex = codex_config("nmlx")["hooks"]
    assert all(
        h["hooks"][0]["type"] == "command" for groups in codex.values() for h in groups
    )


# ------------------------------------------------------------ install / admin


def test_install_merges_and_uninstall_restores(tmp_path, monkeypatch):
    from nmlx.agent_hooks import install

    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = tmp_path / ".claude" / "settings.json"
    cfg.parent.mkdir()
    mine = {"matcher": "Edit", "hooks": [{"type": "command", "command": "prettier"}]}
    original = {"model": "opus", "hooks": {"PostToolUse": [mine]}}
    cfg.write_text(json.dumps(original))

    first = install.install("claude")
    assert first["installed"] and first["complete"]
    install.install("claude")  # idempotent: no duplicate handlers
    data = json.loads(cfg.read_text())
    assert data["model"] == "opus"
    post = data["hooks"]["PostToolUse"]
    assert post[0] == mine and len(post) == 2
    assert len(data["hooks"]["PreToolUse"]) == 1
    assert data["hooks"]["PreToolUse"][0]["matcher"].startswith("Bash|Read|")
    assert (tmp_path / ".claude" / "settings.json.nmlx-backup").exists()

    after = install.uninstall("claude")
    assert not after["installed"]
    assert json.loads(cfg.read_text()) == original


def test_install_refuses_invalid_json(tmp_path, monkeypatch):
    from nmlx.agent_hooks import install

    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = tmp_path / ".codex" / "hooks.json"
    cfg.parent.mkdir()
    cfg.write_text("{oops")
    with pytest.raises(install.InstallError):
        install.install("codex")
    assert cfg.read_text() == "{oops"


def test_admin_routes(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    svc = AgentHooksService(tmp_path / "base")
    app = FastAPI()
    app.include_router(hooks_routes.admin_router)
    hooks_routes.set_service_getter(lambda: svc)
    try:
        with TestClient(app) as c:
            snap = c.get("/admin/api/agent-hooks").json()
            assert snap["settings"]["enabled"] is False
            assert set(snap["agents"]) == {"claude", "codex"}
            body = {**snap["settings"], "enabled": True}
            body["features"]["read_guard"]["mode"] = "on"
            saved = c.put("/admin/api/agent-hooks", json=body).json()
            assert saved["settings"]["enabled"] is True
            assert saved["settings"]["features"]["read_guard"]["mode"] == "on"
            assert load_hooks_settings(tmp_path / "base").enabled is True
            inst = c.post("/admin/api/agent-hooks/install/codex").json()
            assert inst["agents"]["codex"]["installed"] is True
            assert c.post("/admin/api/agent-hooks/install/cursor").status_code == 404
            assert c.get("/admin/api/agent-hooks/stats").json()["enabled"] is True
    finally:
        hooks_routes.set_service_getter(None)
        svc.close()
