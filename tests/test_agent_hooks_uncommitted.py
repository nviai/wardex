# SPDX-License-Identifier: Apache-2.0
"""S1 protect_uncommitted: rm of files git cannot restore asks first.

With Claude Code on a local model, the agent answered a `git clean -fdx` ask
by deleting the same untracked files with `rm` (e2e run, 2026-12-11).
"""

import shutil
import subprocess

import pytest

from wardex.agent_hooks import AgentHooksSettings, rules_safety
from wardex.agent_hooks.dispatcher import Dispatcher

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

ON = {"protect_uncommitted": True, "allowlist": []}


@pytest.fixture
def repo(tmp_path):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / ".gitignore").write_text("build/\n.cache/\n.env\n")
    (tmp_path / "tracked.txt").write_text("a\n")
    (tmp_path / "edited.txt").write_text("b\n")
    git("add", ".")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
    (tmp_path / "edited.txt").write_text("b\nchanged\n")
    (tmp_path / "notes-draft.txt").write_text("my unsaved notes\n")
    (tmp_path / ".env.local").write_text("DEBUG=1\n")
    (tmp_path / ".env").write_text("TOKEN=x\n")
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "out.o").write_text("x")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "draft.md").write_text("wip\n")
    return tmp_path


@pytest.mark.parametrize(
    "command, at_risk",
    [
        # The e2e bypass: same files git clean would have removed.
        ("rm -rf .cache build .env.local notes-draft.txt", [".env.local", "notes-draft.txt"]),
        ("rm edited.txt", ["edited.txt"]),  # unstaged change
        ("rm .env", [".env"]),  # ignored, but a secret: not regenerable
        ("bash -c 'rm notes-draft.txt'", ["notes-draft.txt"]),
        ("cd sub && rm draft.md", ["sub/draft.md"]),
        ("rm -- *.txt", ["edited.txt", "notes-draft.txt"]),
    ],
)  # fmt: skip
def test_deletes_git_cannot_restore_ask(repo, command, at_risk):
    decision = rules_safety.classify_delete(command, str(repo), ON)
    assert decision is not None and decision.action == "ask"
    assert decision.rule == "rm_uncommitted"
    for path in at_risk:
        assert path in decision.reason


@pytest.mark.parametrize(
    "command",
    [
        "rm tracked.txt",  # committed, unchanged: git checkout restores it
        "rm -rf build",  # ignored build output
        "cd build && rm -f out.o",
        "git status",
        "rm missing-file.txt",
    ],
)
def test_recoverable_deletes_pass(repo, command):
    assert rules_safety.classify_delete(command, str(repo), ON) is None


def test_outside_a_repo_off_switch_and_allowlist(repo, tmp_path_factory):
    plain = tmp_path_factory.mktemp("plain")
    (plain / "f.txt").write_text("x")
    assert rules_safety.classify_delete("rm f.txt", str(plain), ON) is None
    assert (
        rules_safety.classify_delete(
            "rm notes-draft.txt", str(repo), {"protect_uncommitted": False}
        )
        is None
    )
    assert (
        rules_safety.classify_delete(
            "rm notes-draft.txt", str(repo), {**ON, "allowlist": ["rm notes-draft.txt"]}
        )
        is None
    )


def test_dispatcher_asks_through_bash_risk(repo):
    settings = AgentHooksSettings.from_dict(
        {"enabled": True, "features": {"bash_risk": {"mode": "on"}}}
    )
    payload = {
        "tool_name": "Bash",
        "cwd": str(repo),
        "tool_input": {"command": "rm -rf .cache build .env.local notes-draft.txt"},
    }
    result = Dispatcher().dispatch(
        "claude_code", "PreToolUse", payload, settings, transport="command"
    )
    out = result.response["hookSpecificOutput"]
    assert out["permissionDecision"] == "ask"
    assert "notes-draft.txt" in out["permissionDecisionReason"]
    codex = Dispatcher().dispatch("codex", "PreToolUse", payload, settings)
    assert codex.response["hookSpecificOutput"]["permissionDecision"] == "deny"
