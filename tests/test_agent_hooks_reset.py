# SPDX-License-Identifier: Apache-2.0
"""Reset feature modes to the recommended defaults (`wardex hooks reset-modes`,
POST /admin/api/agent-hooks/reset-modes, the app's "Reset to recommended")."""

import json
import sys
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from wardex.agent_hooks import AgentHooksService
from wardex.agent_hooks.cli import hooks_command, local_status
from wardex.agent_hooks.config import (
    FEATURE_DEFAULTS,
    AgentHooksSettings,
    load_hooks_settings,
    recommended_modes,
    reset_hooks_modes,
    set_hooks_paused,
)
from wardex.api import hooks_routes

# What an older agent_hooks.json looks like: features stored with the
# defaults of that time, user choices around them, and token-saving features
# that have since been removed (output_compress, cmd_rewrite).
OLD_FILE = {
    "enabled": True,
    "fail_policy": "closed",
    "agents": {"claude_code": True, "codex": False},
    "features": {
        "output_compress": {"mode": "shadow", "threshold_tokens": 9000},
        "bash_risk": {"mode": "shadow", "allowlist": ["make deploy"]},
        "secret_scan": {"mode": "shadow"},
        "generated_guard": {"mode": "on", "globs": ["*.gen.ts"]},
        "cmd_rewrite": {"mode": "on"},
        "rule_check": {"mode": "on"},
    },
    "projects": [{"path": "/repo", "features": {"read_guard": {"mode": "on"}}}],
    "trusted_project_files": [{"path": "/repo/.wardex/hooks.toml", "sha256": "ab"}],
    "llm": {"enabled": True, "model": "qwen"},
    "store_samples": True,
    "holdout_percent": 10,
}


def test_recommended_modes_follow_feature_defaults():
    modes = recommended_modes()
    assert modes == {k: v["mode"] for k, v in FEATURE_DEFAULTS.items()}
    assert modes["bash_risk"] == modes["secret_scan"] == "on"
    assert modes["injection_check"] == "on"
    assert modes["generated_guard"] == "shadow"
    assert modes["auto_dry_run"] == modes["rule_check"] == modes["diff_review"] == "off"
    for removed in ("output_compress", "cmd_rewrite", "test_summary", "read_guard"):
        assert removed not in modes


def test_reset_modes_only_touches_modes():
    settings = AgentHooksSettings.from_dict(OLD_FILE)
    off = settings.modes_off_recommended()
    assert off == {
        "bash_risk": {"mode": "shadow", "recommended": "on"},
        "secret_scan": {"mode": "shadow", "recommended": "on"},
        "generated_guard": {"mode": "on", "recommended": "shadow"},
        "rule_check": {"mode": "on", "recommended": "off"},
    }

    before = settings.to_dict()
    assert settings.reset_modes() == off
    assert settings.modes_off_recommended() == {}
    after = settings.to_dict()
    for name, config in after["features"].items():
        assert config["mode"] == recommended_modes()[name]
        # Knobs stay as the user set them.
        assert {k: v for k, v in config.items() if k != "mode"} == {
            k: v for k, v in before["features"][name].items() if k != "mode"
        }
    assert after["features"]["generated_guard"]["globs"] == ["*.gen.ts"]
    assert after["features"]["bash_risk"]["allowlist"] == ["make deploy"]
    # Removed features were dropped on load.
    assert "output_compress" not in after["features"]
    assert "cmd_rewrite" not in after["features"]
    # Everything that is not a global feature mode is unchanged.
    for key in before:
        if key != "features":
            assert after[key] == before[key], key
    assert settings.reset_modes() == {}


def test_reset_file(tmp_path):
    path = tmp_path / "agent_hooks.json"
    path.write_text(json.dumps(OLD_FILE))
    assert reset_hooks_modes(tmp_path, dry_run=True)
    assert json.loads(path.read_text()) == OLD_FILE  # dry run writes nothing
    changed = reset_hooks_modes(tmp_path)
    assert "bash_risk" in changed and "output_compress" not in changed
    saved = load_hooks_settings(tmp_path)
    assert saved.modes_off_recommended() == {}
    assert saved.enabled and saved.fail_policy == "closed"
    assert saved.projects == OLD_FILE["projects"]
    assert "cmd_rewrite" not in json.loads(path.read_text())["features"]
    mtime = path.stat().st_mtime_ns
    assert reset_hooks_modes(tmp_path) == {}
    assert path.stat().st_mtime_ns == mtime  # nothing to do: not rewritten


def test_reset_without_file_creates_nothing(tmp_path):
    assert reset_hooks_modes(tmp_path) == {}
    assert not (tmp_path / "agent_hooks.json").exists()


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    # Never touch the real ~/.wardex or ~/.claude.
    monkeypatch.setenv("WARDEX_BASE_PATH", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("WARDEX_HOOKS_DISABLE", raising=False)
    (tmp_path / "agent_hooks.json").write_text(json.dumps(OLD_FILE))
    return tmp_path


def test_cli_reset_modes(cli_env, capsys):
    status = local_status(cli_env)
    assert status["modes_off_recommended"]["bash_risk"]["recommended"] == "on"
    assert hooks_command(SimpleNamespace(hooks_action="status", json=False)) == 0
    out = capsys.readouterr().out
    assert "Modes not at recommended" in out and "wardex hooks reset-modes" in out

    args = SimpleNamespace(hooks_action="reset-modes", dry_run=True)
    assert hooks_command(args) == 0
    assert "Would set bash_risk: shadow -> on" in capsys.readouterr().out
    assert load_hooks_settings(cli_env).modes_off_recommended()

    set_hooks_paused(cli_env, True)
    token = cli_env / "agent_hooks.token"
    token.write_text("tok\n")
    args = SimpleNamespace(hooks_action="reset-modes", dry_run=False)
    assert hooks_command(args) == 0
    assert "Set generated_guard: on -> shadow" in capsys.readouterr().out
    hooks = load_hooks_settings(cli_env)
    assert hooks.modes_off_recommended() == {} and hooks.enabled
    # Pause marker and token are separate files and stay as they were.
    assert (cli_env / "agent_hooks.paused").exists()
    assert token.read_text() == "tok\n"

    assert hooks_command(args) == 0
    assert "already" in capsys.readouterr().out
    assert hooks_command(SimpleNamespace(hooks_action="status", json=False)) == 0
    assert "Modes not at recommended" not in capsys.readouterr().out


def test_cli_parser_knows_reset_modes(tmp_path, monkeypatch):
    from wardex import cli as wardex_cli
    from wardex.agent_hooks import cli as hooks_cli

    monkeypatch.setenv("WARDEX_BASE_PATH", str(tmp_path))
    seen = []
    monkeypatch.setattr(
        hooks_cli,
        "hooks_command",
        lambda args: seen.append((args.hooks_action, args.dry_run)) or 0,
    )
    for argv, expected in (
        (["reset-modes"], ("reset-modes", False)),
        (["reset-modes", "--dry-run"], ("reset-modes", True)),
    ):
        monkeypatch.setattr(sys, "argv", ["wardex", "hooks", *argv])
        with pytest.raises(SystemExit) as exc:
            wardex_cli.main()
        assert exc.value.code == 0
        assert seen[-1] == expected


def test_admin_reset_route(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    base = tmp_path / "base"
    base.mkdir()
    (base / "agent_hooks.json").write_text(json.dumps(OLD_FILE))
    svc = AgentHooksService(base)
    app = FastAPI()
    app.include_router(hooks_routes.admin_router)
    hooks_routes.set_service_getter(lambda: svc)
    try:
        with TestClient(app) as c:
            snap = c.get("/admin/api/agent-hooks").json()
            assert snap["recommended_modes"] == recommended_modes()
            assert snap["modes_off_recommended"]["bash_risk"] == {
                "mode": "shadow",
                "recommended": "on",
            }
            r = c.post("/admin/api/agent-hooks/reset-modes")
            assert r.status_code == 200
            snap = r.json()
            assert snap["modes_off_recommended"] == {}
            settings = snap["settings"]
            assert settings["enabled"] is True
            assert settings["fail_policy"] == "closed"
            assert settings["features"]["generated_guard"]["mode"] == "shadow"
            assert settings["features"]["generated_guard"]["globs"] == ["*.gen.ts"]
            assert "output_compress" not in settings["features"]
            assert settings["projects"] == OLD_FILE["projects"]
            assert svc.settings().feature("bash_risk")["mode"] == "on"
    finally:
        hooks_routes.set_service_getter(None)
        svc.close()
