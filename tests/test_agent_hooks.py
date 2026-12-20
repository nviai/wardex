# SPDX-License-Identifier: Apache-2.0
"""Agent hooks: rules, modes, metrics, HTTP route and CLI shim."""

import io
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from wardex.agent_hooks import AgentHooksService, AgentHooksSettings
from wardex.agent_hooks.cli import run_hook
from wardex.agent_hooks.config import (
    FEATURE_DEFAULTS,
    load_hooks_settings,
    save_hooks_settings,
)
from wardex.agent_hooks.dispatcher import Dispatcher
from wardex.agent_hooks.metrics import HookMetrics
from wardex.api import hooks_routes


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


# --------------------------------------------------------------- dispatcher


class TestDispatcher:
    def test_disabled_does_nothing(self, tmp_path):
        result = Dispatcher().dispatch(
            "claude_code", "PreToolUse", _bash_pre("git push --force"),
            AgentHooksSettings(),
        )  # fmt: skip
        assert result.response == {} and result.records == []

    def test_shadow_records_but_returns_empty(self, tmp_path):
        result = Dispatcher().dispatch(
            "claude_code", "PreToolUse", _bash_pre("git push --force"),
            _settings(bash_risk="shadow"), transport="command",
        )  # fmt: skip
        assert result.response == {}
        assert [r.decision for r in result.records if r.feature == "bash_risk"] == [
            "ask"
        ]

    def test_on_asks(self, tmp_path):
        result = Dispatcher().dispatch(
            "claude_code", "PreToolUse", _bash_pre("git push --force"),
            _settings(bash_risk="on"), transport="command",
        )  # fmt: skip
        assert result.response["hookSpecificOutput"]["permissionDecision"] == "ask"

    def test_http_dry_run_skipped_in_auto_mode(self, tmp_path):
        result = Dispatcher().dispatch(
            "claude_code", "PreToolUse",
            _bash_pre("terraform apply", permission_mode="auto"),
            _settings(auto_dry_run="on", bash_risk="off"), transport="http",
        )  # fmt: skip
        assert result.response == {}
        assert [r.decision for r in result.records if r.feature == "auto_dry_run"] == [
            "skip_auto"
        ]

    def test_codex_argv_command(self, tmp_path):
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": ["bash", "-lc", "terraform apply"]},
        }
        result = Dispatcher().dispatch(
            "codex",
            "PreToolUse",
            payload,
            _settings(auto_dry_run="on", bash_risk="off"),
            transport="command",
        )
        assert result.response["hookSpecificOutput"]["updatedInput"]["command"] == [
            "bash", "-lc", "terraform plan",
        ]  # fmt: skip

    def test_project_override(self, tmp_path):
        settings = AgentHooksSettings.from_dict(
            {
                "enabled": True,
                "features": {"bash_risk": {"mode": "on"}},
                "projects": [
                    {
                        "path": str(tmp_path),
                        "features": {"bash_risk": {"mode": "off"}},
                    }
                ],
            }
        )
        inside = _bash_pre("git push --force", cwd=str(tmp_path / "sub"))
        outside = _bash_pre("git push --force", cwd="/")
        d = Dispatcher()
        inside_records = d.dispatch(
            "claude_code", "PreToolUse", inside, settings, transport="command"
        ).records
        assert [r for r in inside_records if r.feature == "bash_risk"] == []
        assert d.dispatch(
            "claude_code", "PreToolUse", outside, settings, transport="command"
        ).response

    @pytest.mark.parametrize("event", ["SessionStart", "PreModelSwitch"])
    def test_removed_events_have_no_opinion(self, event):
        # Hooks installed before the token features were removed still call
        # these; every feature on, the answer is still "no opinion".
        settings = AgentHooksSettings.from_dict(
            {"enabled": True, "features": {k: {"mode": "on"} for k in FEATURE_DEFAULTS}}
        )
        payload = {"hook_event_name": event, "source": "resume", "context_tokens": 182340}
        result = Dispatcher().dispatch("claude_code", event, payload, settings)
        assert result.response == {} and result.records == []


# -------------------------------------------------------------- settings/metrics


def test_settings_roundtrip_and_validation():
    data = {
        "enabled": "true",
        "fail_policy": "nope",
        "features": {
            "bash_risk": {"mode": "loud"},
            "generated_guard": {"mode": "on", "action": "deny"},
            # Removed token features: loaded files may still carry them.
            "cmd_rewrite": {"mode": "on"},
            "output_compress": {"mode": "on", "threshold_tokens": 10},
        },
    }
    s = AgentHooksSettings.from_dict(data)
    assert s.enabled is True and s.fail_policy == "open"
    assert s.feature("bash_risk")["mode"] == "on"
    assert s.feature("generated_guard")["action"] == "deny"
    assert set(s.to_dict()["features"]) == set(FEATURE_DEFAULTS)
    assert "cmd_rewrite" not in s.to_dict()["features"]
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

    from wardex.agent_hooks.cli import hooks_command

    monkeypatch.setenv("WARDEX_BASE_PATH", str(tmp_path))
    args = SimpleNamespace(hooks_action="set", target="master", value="on")
    assert hooks_command(args) == 0
    args = SimpleNamespace(hooks_action="set", target="generated_guard", value="on")
    assert hooks_command(args) == 0
    saved = load_hooks_settings(tmp_path)
    assert saved.enabled and saved.feature("generated_guard")["mode"] == "on"
    assert not (tmp_path / "settings.json").exists()
    bad = SimpleNamespace(hooks_action="set", target="generated_guard", value="loud")
    assert hooks_command(bad) == 1


def test_metrics_summary(tmp_path):
    m = HookMetrics(tmp_path / "hooks.sqlite3")
    m.record(feature="bash_risk", agent="claude_code", mode="on", decision="ask",
             latency_ms=2.0)  # fmt: skip
    m.record(
        feature="bash_risk",
        agent="claude_code",
        mode="on",
        decision="pass",
        latency_ms=1.0,
    )
    m.record(feature="bash_risk", agent="claude_code", mode="on", decision="override")
    f = m.summary()["features"]["bash_risk"]
    assert f["events"] == 3 and f["applied"] == 1 and f["invocations"] == 2
    assert f["overrides"] == 1 and f["override_rate"] == pytest.approx(1.0)
    m.close()


# --------------------------------------------------------------- HTTP / CLI


@pytest.fixture
def service(tmp_path):
    (tmp_path / "agent_hooks.json").write_text(
        json.dumps({"enabled": True, "features": {"bash_risk": {"mode": "on"}}})
    )
    svc = AgentHooksService(tmp_path)
    yield svc
    svc.close()


@pytest.fixture
def client(service):
    app = FastAPI()
    app.include_router(hooks_routes.router)
    app.include_router(hooks_routes.event_router)
    hooks_routes.set_service_getter(lambda: service)
    with TestClient(app) as c:
        yield c
    hooks_routes.set_service_getter(None)


def test_route_and_live_settings_reload(client, service, tmp_path):
    r = client.post(
        "/v1/hooks/claude/pre-tool-use?transport=command",
        json=_bash_pre("git push --force"),
    )
    assert r.json()["hookSpecificOutput"]["permissionDecision"] == "ask"
    # Flip the switch in agent_hooks.json: the next call sees it, no restart.
    import os
    import time

    (tmp_path / "agent_hooks.json").write_text(json.dumps({"enabled": False}))
    os.utime(tmp_path / "agent_hooks.json", (time.time() + 5, time.time() + 5))
    assert (
        client.post(
            "/v1/hooks/claude/pre-tool-use", json=_bash_pre("git push --force")
        ).json()
        == {}
    )
    stats = client.get("/v1/hooks/stats").json()
    assert stats["enabled"] is False
    assert stats["features"]["bash_risk"]["decisions"]["ask"] == 1
    assert "benefit" not in stats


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
    monkeypatch.setenv("WARDEX_BASE_PATH", str(tmp_path))
    out = io.StringIO()
    code = run_hook("pre-tool-use", "codex", url=stub_server, api_key="k",
                    stdin=io.StringIO(json.dumps(_bash_pre("ls"))), stdout=out)  # fmt: skip
    assert code == 0 and json.loads(out.getvalue())["hookSpecificOutput"]
    path, body, auth = _StubHandler.seen[0]
    assert path == "/v1/hooks/codex/pre-tool-use?transport=command"
    assert body["tool_input"]["command"] == "ls" and auth == "Bearer k"


def test_cli_shim_failure_policy(tmp_path, monkeypatch):
    monkeypatch.setenv("WARDEX_BASE_PATH", str(tmp_path))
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
    monkeypatch.setenv("WARDEX_HOOKS_DISABLE", "1")
    assert (
        run_hook(
            "pre-tool-use", "codex", url=dead, stdin=io.StringIO(payload), stderr=err
        )
        == 0
    )


# ------------------------------------------------------------ install / admin


def test_install_merges_and_uninstall_restores(tmp_path, monkeypatch):
    from wardex.agent_hooks import install

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("WARDEX_BASE_PATH", str(tmp_path / "base"))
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
    # PreToolUse is a command hook (input rewrites); results go over http.
    assert [g["matcher"] for g in data["hooks"]["PreToolUse"]] == [
        "Bash|Write|Edit|MultiEdit|NotebookEdit|Grep",
    ]
    assert "WebFetch" in post[1]["matcher"] and "mcp__.*" in post[1]["matcher"]
    assert set(data["hooks"]) == {"PreToolUse", "PostToolUse"}
    assert (tmp_path / ".claude" / "settings.json.wardex-backup").exists()

    after = install.uninstall("claude")
    assert not after["installed"]
    assert json.loads(cfg.read_text()) == original


def test_install_refuses_invalid_json(tmp_path, monkeypatch):
    from wardex.agent_hooks import install

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("WARDEX_BASE_PATH", str(tmp_path / "base"))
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
            body["features"]["generated_guard"]["mode"] = "on"
            # An older app may still send a removed feature: it is dropped.
            body["features"]["read_guard"] = {"mode": "on"}
            saved = c.put("/admin/api/agent-hooks", json=body).json()
            assert saved["settings"]["enabled"] is True
            assert saved["settings"]["features"]["generated_guard"]["mode"] == "on"
            assert "read_guard" not in saved["settings"]["features"]
            assert load_hooks_settings(tmp_path / "base").enabled is True
            inst = c.post("/admin/api/agent-hooks/install/codex").json()
            assert inst["agents"]["codex"]["installed"] is True
            assert c.post("/admin/api/agent-hooks/install/cursor").status_code == 404
            assert c.get("/admin/api/agent-hooks/stats").json()["enabled"] is True
    finally:
        hooks_routes.set_service_getter(None)
        svc.close()
