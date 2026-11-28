# SPDX-License-Identifier: Apache-2.0
"""nmlx claude / use / env: nothing global changes unless asked, exact restore."""

import json
import os
import subprocess
from types import SimpleNamespace

import pytest

from nmlx.gateway import cli


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("NMLX_BASE_PATH", str(tmp_path / ".nmlx-base"))
    return tmp_path


def test_merge_custom_headers_replaces_only_ours():
    merged = cli.merge_custom_headers(
        "X-Team: a\nX-NMLX-Key: old\nX-NMLX-Route: claude",
        {"X-NMLX-Key": "new", "X-NMLX-Route": "auto"},
    )
    assert merged == "X-Team: a\nX-NMLX-Key: new\nX-NMLX-Route: auto"
    assert "X-NMLX-Key" not in cli.merge_custom_headers("", {"X-NMLX-Key": ""})


def test_env_output_survives_eval(home, capsys):
    cli.env_command(SimpleNamespace(route="auto"))
    script = capsys.readouterr().out + '\nprintf "%s" "$ANTHROPIC_CUSTOM_HEADERS"'
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True).stdout
    # No API key in this base path: the only header line is the route.
    assert out == "X-NMLX-Route: auto"


def test_use_gateway_then_direct_restores_bytes(home):
    path = home / ".claude" / "settings.json"
    path.parent.mkdir()
    original = {
        "model": "opus",
        "env": {"ANTHROPIC_CUSTOM_HEADERS": "X-Team: a", "FOO": "1"},
    }
    path.write_text(json.dumps(original, indent=2) + "\n")
    before = path.read_text()

    assert cli.use_command(SimpleNamespace(target="gateway", route="auto")) == 0
    data = json.loads(path.read_text())
    assert data["env"]["ANTHROPIC_BASE_URL"].endswith("/gateway/claude")
    assert data["env"]["ANTHROPIC_CUSTOM_HEADERS"].startswith("X-Team: a\n")
    assert data["env"]["FOO"] == "1" and data["model"] == "opus"
    # Running it twice must not lose the true original.
    cli.use_command(SimpleNamespace(target="gateway", route="claude"))

    assert cli.use_command(SimpleNamespace(target="direct", route=None)) == 0
    assert path.read_text() == before
    assert not (json.loads((home / ".nmlx" / "managed.json").read_text()))


def test_use_direct_keeps_user_edits(home, capsys):
    path = home / ".claude" / "settings.json"
    path.parent.mkdir()
    path.write_text("{}")
    cli.use_command(SimpleNamespace(target="gateway", route=None))
    data = json.loads(path.read_text())
    data["env"]["ANTHROPIC_BASE_URL"] = "https://my-proxy.example"
    path.write_text(json.dumps(data))
    cli.use_command(SimpleNamespace(target="direct", route=None))
    after = json.loads(path.read_text())
    assert after["env"] == {"ANTHROPIC_BASE_URL": "https://my-proxy.example"}
    assert "changed since" in capsys.readouterr().out


def test_claude_command_execs_with_layer_and_own_login(home, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-leak")
    monkeypatch.setattr(cli, "server_healthy", lambda base: True)
    monkeypatch.setattr(cli, "claude_auth_status", lambda: {"loggedIn": True})
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/bin/{name}")
    captured = {}

    def fake_exec(binary, argv, env):
        captured.update(binary=binary, argv=argv, env=env)

    monkeypatch.setattr(os, "execvpe", fake_exec)
    args = SimpleNamespace(
        route="auto", fallback="claude-sonnet-5-5", local_model="qwen"
    )
    assert cli.claude_command(args, ["-p", "hi"]) == 0
    env = captured["env"]
    assert "ANTHROPIC_API_KEY" not in env
    assert env["ANTHROPIC_BASE_URL"].endswith("/gateway/claude")
    headers = env["ANTHROPIC_CUSTOM_HEADERS"].splitlines()
    assert "X-NMLX-Route: auto" in headers and "X-NMLX-Local-Model: qwen" in headers
    assert "X-NMLX-Fallback: claude-sonnet-5-5" in headers
    layer = home / ".nmlx" / "claude-settings.json"
    assert captured["argv"] == ["/bin/claude", "--settings", str(layer), "-p", "hi"]
    assert oct(layer.stat().st_mode)[-3:] == "600"
    assert not (home / ".claude").exists()  # nothing global written


def test_codex_auto_needs_the_server(home, monkeypatch, capsys):
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(cli, "server_healthy", lambda base: False)
    assert cli.codex_command(SimpleNamespace(route="auto", local_model=None), []) == 1
    assert "not running" in capsys.readouterr().out


def test_api_key_fallback_flag_is_a_switch_not_a_key(home, capsys):
    env = cli.gateway_env("http://h", None, route="auto", api_key_fallback="on")
    assert "X-NMLX-API-Key-Fallback: on" in env["ANTHROPIC_CUSTOM_HEADERS"]
    assert "X-NMLX-API-Key-Fallback" not in cli.gateway_env("http://h", None)[
        "ANTHROPIC_CUSTOM_HEADERS"
    ]
    cli.env_command(SimpleNamespace(route="auto", api_key_fallback="off"))
    assert "X-NMLX-API-Key-Fallback: off" in capsys.readouterr().out


def test_status_shows_api_key_usage_without_the_key(home, monkeypatch, capsys):
    gateway = {
        "config": {
            "mode": "auto", "fallback_chain": [], "local_model": "qwen",
            "api_key_fallback": True,
            "api_key": {"configured": True, "source": "settings", "last4": "9z8y"},
        },
        "quota": {"buckets": {}},
        "api_key_usage": {
            "today": {"requests": 3, "input_tokens": 1000,
                      "cache_creation_input_tokens": 200, "output_tokens": 50,
                      "cache_read_input_tokens": 9000},
            "capped_tokens_today": 1250, "daily_token_limit": 100000,
        },
        "counters": {"api_key": 3, "fallback": 1},
    }  # fmt: skip
    monkeypatch.setattr(cli, "server_healthy", lambda base: True)
    monkeypatch.setattr(cli, "_get_json", lambda url, key, timeout=5.0: gateway)
    monkeypatch.setattr(cli, "claude_auth_status", lambda: None)
    assert cli.status_command(SimpleNamespace(json=False)) == 0
    out = capsys.readouterr().out
    line = next(ln for ln in out.splitlines() if ln.startswith("API key"))
    assert "fallback on" in line and "key …9z8y" in line
    assert "today 3 req, 1,200 in / 50 out / 9,000 cache-read tokens" in line
    assert "cap 1,250/100,000/day" in line
    assert "api_key 3" in out
