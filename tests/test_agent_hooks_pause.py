# SPDX-License-Identifier: Apache-2.0
"""Kill switch: <base>/agent_hooks.paused (menu bar "Pause agent hooks")."""

import io
import json
import socket
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from wardex.agent_hooks import AgentHooksService
from wardex.agent_hooks.cli import format_stats, hooks_command, local_status, run_hook
from wardex.agent_hooks.config import (
    PAUSE_FILENAME,
    hooks_paused,
    load_hooks_settings,
    pause_info,
    set_hooks_paused,
)
from wardex.api import hooks_routes


def _bash_pre(command):
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": command},
    }


# bash_risk asks before this one.
FORCE_PUSH = "git push --force origin main"


def test_marker_roundtrip(tmp_path):
    assert not hooks_paused(tmp_path)
    assert pause_info(tmp_path) == {"paused": False, "paused_at": None, "by": None}
    path = set_hooks_paused(tmp_path, True, by="app")
    assert path.name == PAUSE_FILENAME and oct(path.stat().st_mode)[-3:] == "600"
    info = pause_info(tmp_path)
    assert info["paused"] and info["by"] == "app" and info["paused_at"] > 0
    set_hooks_paused(tmp_path, True)  # idempotent
    set_hooks_paused(tmp_path, False)
    set_hooks_paused(tmp_path, False)
    assert not hooks_paused(tmp_path)
    # Any file counts, even an empty or garbled one (the app may write "").
    (tmp_path / PAUSE_FILENAME).write_text("not json")
    assert pause_info(tmp_path)["paused"] is True


def test_shim_returns_at_once_when_paused_even_fail_closed(tmp_path, monkeypatch):
    """A hung server must not delay the agent: no connection is attempted."""
    monkeypatch.setenv("WARDEX_BASE_PATH", str(tmp_path))
    (tmp_path / "agent_hooks.json").write_text(
        json.dumps({"enabled": True, "fail_policy": "closed"})
    )
    # A listening socket that never accepts/answers = a hung server.
    hung = socket.socket()
    hung.bind(("127.0.0.1", 0))
    hung.listen(0)
    url = f"http://127.0.0.1:{hung.getsockname()[1]}"
    try:
        set_hooks_paused(tmp_path, True)
        stdin, out = io.StringIO(json.dumps(_bash_pre("ls"))), io.StringIO()
        import time

        started = time.monotonic()
        assert run_hook("pre-tool-use", "codex", url=url, timeout=5,
                        stdin=stdin, stdout=out) == 0  # fmt: skip
        assert time.monotonic() - started < 1 and out.getvalue() == ""
        # Unpaused + fail closed: the same hung server now blocks (exit 2).
        set_hooks_paused(tmp_path, False)
        err = io.StringIO()
        assert run_hook("pre-tool-use", "codex", url=url, timeout=0.3,
                        stdin=io.StringIO(json.dumps(_bash_pre("ls"))),
                        stderr=err) == 2  # fmt: skip
    finally:
        hung.close()


def test_service_answers_nothing_and_records_nothing_while_paused(tmp_path):
    (tmp_path / "agent_hooks.json").write_text(
        json.dumps({"enabled": True, "features": {"bash_risk": {"mode": "on"}}})
    )
    svc = AgentHooksService(tmp_path)
    try:
        assert svc.handle("claude_code", "PreToolUse", _bash_pre(FORCE_PUSH),
                          transport="command")  # fmt: skip
        set_hooks_paused(tmp_path, True)
        assert svc.handle("claude_code", "PreToolUse", _bash_pre(FORCE_PUSH),
                          transport="command") == {}  # fmt: skip
        stats = svc.stats()
        assert stats["paused"] is True
        assert stats["features"]["bash_risk"]["decisions"]["ask"] == 1
        assert "paused" in format_stats(stats).splitlines()[0]
        set_hooks_paused(tmp_path, False)
        assert svc.handle("claude_code", "PreToolUse", _bash_pre(FORCE_PUSH),
                          transport="command")  # fmt: skip
    finally:
        svc.close()


def test_http_route_and_admin_snapshot(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    base = tmp_path / "base"
    base.mkdir()
    (base / "agent_hooks.json").write_text(
        json.dumps({"enabled": True, "features": {"bash_risk": {"mode": "on"}}})
    )
    svc = AgentHooksService(base)
    app = FastAPI()
    app.include_router(hooks_routes.router)
    app.include_router(hooks_routes.event_router)
    app.include_router(hooks_routes.admin_router)
    hooks_routes.set_service_getter(lambda: svc)
    try:
        with TestClient(app) as c:
            assert c.get("/admin/api/agent-hooks").json()["pause"]["paused"] is False
            set_hooks_paused(base, True, by="app")
            r = c.post("/v1/hooks/claude/pre-tool-use", json=_bash_pre(FORCE_PUSH))
            assert r.status_code == 200 and r.json() == {}
            snap = c.get("/admin/api/agent-hooks").json()
            assert snap["pause"]["paused"] is True and snap["pause"]["by"] == "app"
            # Saving settings from the app keeps the pause (separate file).
            c.put("/admin/api/agent-hooks", json=snap["settings"])
            assert hooks_paused(base)
            assert c.get("/v1/hooks/stats").json()["paused"] is True
    finally:
        hooks_routes.set_service_getter(None)
        svc.close()


def test_admin_pause_endpoint_sets_and_clears_the_marker(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    base = tmp_path / "base"
    base.mkdir()
    settings_file = base / "agent_hooks.json"
    settings_file.write_text(
        json.dumps({"enabled": True, "features": {"bash_risk": {"mode": "on"}}})
    )
    before = settings_file.read_text()
    svc = AgentHooksService(base)
    app = FastAPI()
    app.include_router(hooks_routes.event_router)
    app.include_router(hooks_routes.admin_router)
    hooks_routes.set_service_getter(lambda: svc)
    try:
        with TestClient(app) as c:
            r = c.post("/admin/api/agent-hooks/pause", json={"paused": True})
            assert r.status_code == 200, r.text
            assert r.json()["pause"]["paused"] is True
            assert r.json()["pause"]["by"] == "web"
            assert hooks_paused(base)
            # Paused hooks answer nothing.
            r = c.post("/v1/hooks/claude/pre-tool-use", json=_bash_pre(FORCE_PUSH))
            assert r.json() == {}
            # Idempotent, and the settings file is left alone.
            assert c.post("/admin/api/agent-hooks/pause", json={"paused": True}).status_code == 200
            assert settings_file.read_text() == before

            r = c.post("/admin/api/agent-hooks/pause", json={"paused": False})
            assert r.status_code == 200 and r.json()["pause"]["paused"] is False
            assert not hooks_paused(base)
            r = c.post("/v1/hooks/claude/pre-tool-use", json=_bash_pre(FORCE_PUSH))
            assert r.json() != {}

            for bad in ({}, {"paused": "yes"}, {"paused": 1}, [True], None):
                r = c.post("/admin/api/agent-hooks/pause", json=bad)
                assert r.status_code == 422, bad
            assert not hooks_paused(base)
    finally:
        hooks_routes.set_service_getter(None)
        svc.close()


def test_cli_pause_resume_status(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("WARDEX_BASE_PATH", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("WARDEX_HOOKS_DISABLE", raising=False)
    (tmp_path / "agent_hooks.json").write_text(json.dumps({"enabled": True}))
    before = (tmp_path / "agent_hooks.json").read_text()

    assert hooks_command(SimpleNamespace(hooks_action="pause")) == 0
    assert hooks_paused(tmp_path) and pause_info(tmp_path)["by"] == "cli"
    # Pausing never rewrites agent_hooks.json: the master switch is untouched.
    assert (tmp_path / "agent_hooks.json").read_text() == before
    assert load_hooks_settings(tmp_path).enabled is True

    capsys.readouterr()
    assert hooks_command(SimpleNamespace(hooks_action="status", json=False)) == 0
    assert "paused" in capsys.readouterr().out
    status = local_status(tmp_path)
    assert status["pause"]["paused"] and status["enabled"]
    assert set(status["agents"]) == {"claude", "codex"}

    assert hooks_command(SimpleNamespace(hooks_action="resume")) == 0
    assert not hooks_paused(tmp_path)
    capsys.readouterr()
    assert hooks_command(SimpleNamespace(hooks_action="status", json=True)) == 0
    assert json.loads(capsys.readouterr().out)["pause"]["paused"] is False


def test_cli_parser_knows_pause_resume_status(tmp_path, monkeypatch):
    import sys

    import pytest

    from wardex import cli as wardex_cli
    from wardex.agent_hooks import cli as hooks_cli

    # Never touch the real ~/.wardex, and stop at dispatch.
    monkeypatch.setenv("WARDEX_BASE_PATH", str(tmp_path))
    seen = []
    monkeypatch.setattr(
        hooks_cli, "hooks_command", lambda args: seen.append(args.hooks_action) or 0
    )
    for verb in ("pause", "resume", "status"):
        monkeypatch.setattr(sys, "argv", ["wardex", "hooks", verb])
        with pytest.raises(SystemExit) as exc:
            wardex_cli.main()
        assert exc.value.code == 0
    assert seen == ["pause", "resume", "status"]
    assert not hooks_paused(tmp_path)
