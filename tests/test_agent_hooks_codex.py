# SPDX-License-Identifier: Apache-2.0
"""Agent hooks against Codex's real hook wire format.

Payloads and accepted outputs follow the JSON schemas Codex generates in
``codex-rs/hooks/schema/generated/*.command.{input,output}.schema.json`` and
the output parser in ``codex-rs/hooks/src/events/pre_tool_use.rs`` (openai/
codex main, 2026-11-22):

* shell calls arrive as ``tool_name: "Bash"``, ``tool_input: {"command": str}``
  and ``tool_response`` is the output string;
* file edits arrive as ``tool_name: "apply_patch"`` with the patch text in
  ``tool_input.command`` (``Write``/``Edit`` are only matcher aliases);
* ``updatedInput`` is applied only together with ``permissionDecision:
  "allow"``; without it the output is invalid and the rewrite is dropped;
* ``permissionDecision: "ask"`` is unsupported (fails open).
"""

from __future__ import annotations

from wardex.agent_hooks import install
from wardex.agent_hooks.config import AgentHooksSettings
from wardex.agent_hooks.dispatcher import Dispatcher

# Built at runtime so the repo-wide secret scan test stays clean.
AKID = "AKIA" + "2E0A8F3B244C9986"
SAK = "q8Xv3Lr0Tz9pWm2Ks7Nd" + "4Hb6Yc1Fg5Ja8Ue0RiO"


def _settings(**features):
    return AgentHooksSettings.from_dict(
        {"enabled": True, "features": {k: {"mode": v} for k, v in features.items()}}
    )


def _base(event, cwd, **extra):
    return {
        "hook_event_name": event,
        "session_id": "019a-codex",
        "turn_id": "t1",
        "transcript_path": None,
        "cwd": str(cwd),
        "model": "gpt-5.5-codex",
        "permission_mode": "default",
        "tool_use_id": "call_1",
        **extra,
    }


def _patch(*sections: str) -> str:
    return "*** Begin Patch\n" + "".join(sections) + "*** End Patch\n"


def _codex_accepts_pre(output: dict) -> bool:
    """Mirror of Codex's validity rules for a PreToolUse hook output."""
    hso = output.get("hookSpecificOutput") or {}
    decision = hso.get("permissionDecision")
    if "updatedInput" in hso and decision != "allow":
        return False
    if decision == "allow" and "updatedInput" not in hso:
        return False
    if decision == "ask":
        return False
    return not (
        decision == "deny" and not (hso.get("permissionDecisionReason") or "").strip()
    )


def test_codex_rewrite_is_sent_with_allow(tmp_path):
    payload = _base(
        "PreToolUse", tmp_path, tool_name="Bash", tool_input={"command": "git status"}
    )
    result = Dispatcher(tmp_path).dispatch(
        "codex", "PreToolUse", payload, _settings(cmd_rewrite="on"), transport="command"
    )
    hso = result.response["hookSpecificOutput"]
    assert hso["updatedInput"]["command"].startswith("git status --short")
    assert hso["permissionDecision"] == "allow"
    assert _codex_accepts_pre(result.response)


def test_claude_rewrite_does_not_auto_allow(tmp_path):
    # For Claude Code "allow" would skip the user's permission prompt.
    payload = _base(
        "PreToolUse", tmp_path, tool_name="Bash", tool_input={"command": "git status"}
    )
    result = Dispatcher(tmp_path).dispatch(
        "claude_code",
        "PreToolUse",
        payload,
        _settings(cmd_rewrite="on"),
        transport="command",
    )
    assert "permissionDecision" not in result.response["hookSpecificOutput"]


def test_codex_risky_command_is_denied_not_asked(tmp_path):
    payload = _base(
        "PreToolUse",
        tmp_path,
        tool_name="Bash",
        tool_input={"command": "git push --force origin main"},
    )
    result = Dispatcher(tmp_path).dispatch(
        "codex", "PreToolUse", payload, _settings(bash_risk="on"), transport="command"
    )
    assert result.response["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert _codex_accepts_pre(result.response)


def test_codex_apply_patch_secret_is_denied(tmp_path):
    patch = _patch(
        "*** Add File: src/aws.py\n",
        f'+ACCESS_KEY_ID = "{AKID}"\n',
        f'+SECRET = "{SAK}"\n',
    )
    payload = _base(
        "PreToolUse", tmp_path, tool_name="apply_patch", tool_input={"command": patch}
    )
    result = Dispatcher(tmp_path).dispatch(
        "codex", "PreToolUse", payload, _settings(secret_scan="on"), transport="command"
    )
    hso = result.response["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    assert AKID not in hso["permissionDecisionReason"]  # masked
    assert _codex_accepts_pre(result.response)
    assert [r.decision for r in result.records if r.feature == "secret_scan"] == [
        "deny"
    ]


def test_codex_apply_patch_only_scans_added_lines(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/aws.py").write_text(f'KEY = "{AKID}"\n')
    patch = _patch(
        "*** Update File: src/aws.py\n",
        "@@\n",
        f'-KEY = "{AKID}"\n',
        '+KEY = os.environ["AWS_ACCESS_KEY_ID"]\n',
    )
    payload = _base(
        "PreToolUse", tmp_path, tool_name="apply_patch", tool_input={"command": patch}
    )
    result = Dispatcher(tmp_path).dispatch(
        "codex", "PreToolUse", payload, _settings(secret_scan="on"), transport="command"
    )
    assert result.response == {}
    assert [r.decision for r in result.records if r.feature == "secret_scan"] == [
        "pass"
    ]


def test_codex_apply_patch_generated_file_is_denied(tmp_path):
    gen = tmp_path / "api_pb2.py"
    gen.write_text(
        "# Generated by the protocol buffer compiler.  DO NOT EDIT!\nX = 1\n"
    )
    patch = _patch("*** Update File: api_pb2.py\n", "@@\n", "-X = 1\n", "+X = 2\n")
    payload = _base(
        "PreToolUse", tmp_path, tool_name="apply_patch", tool_input={"command": patch}
    )
    result = Dispatcher(tmp_path).dispatch(
        "codex",
        "PreToolUse",
        payload,
        _settings(generated_guard="on"),
        transport="command",
    )
    # generated_guard asks by default; Codex has no ask, so it is a deny.
    assert result.response["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert _codex_accepts_pre(result.response)


def test_codex_apply_patch_multi_file_blocks_on_any(tmp_path):
    patch = _patch(
        "*** Add File: README.md\n", "+hello\n",
        "*** Add File: conf.py\n", f'+K = "{AKID}"\n',
    )  # fmt: skip
    payload = _base(
        "PreToolUse", tmp_path, tool_name="apply_patch", tool_input={"command": patch}
    )
    result = Dispatcher(tmp_path).dispatch(
        "codex", "PreToolUse", payload, _settings(secret_scan="on"), transport="command"
    )
    assert result.response["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_codex_apply_patch_shadow_measures_only(tmp_path):
    patch = _patch("*** Add File: a.py\n", f'+K = "{AKID}"\n')
    payload = _base(
        "PreToolUse", tmp_path, tool_name="apply_patch", tool_input={"command": patch}
    )
    result = Dispatcher(tmp_path).dispatch(
        "codex",
        "PreToolUse",
        payload,
        _settings(secret_scan="shadow"),
        transport="command",
    )
    assert result.response == {}
    assert [r.decision for r in result.records if r.feature == "secret_scan"] == [
        "deny"
    ]


def test_codex_post_tool_use_string_response_is_measured_not_replaced(tmp_path):
    out = "\n".join(f"line {i} " + "x" * 60 for i in range(2000))
    payload = _base(
        "PostToolUse",
        tmp_path,
        tool_name="Bash",
        tool_input={"command": "./build.sh"},
        tool_response=out,
    )
    result = Dispatcher(tmp_path).dispatch(
        "codex",
        "PostToolUse",
        payload,
        _settings(output_compress="on"),
        transport="command",
    )
    hso = result.response.get("hookSpecificOutput", {})
    # Codex rejects updatedMCPToolOutput / has no updatedToolOutput.
    assert "updatedToolOutput" not in hso and "updatedMCPToolOutput" not in hso
    rec = [r for r in result.records if r.feature == "output_compress"]
    assert rec and rec[0].tokens_before > rec[0].tokens_after


def test_codex_install_matches_apply_patch():
    hooks = install.build_hooks("codex", ["/bin/wardex"])
    matcher = hooks["PreToolUse"][0]["matcher"]
    assert "Bash" in matcher.split("|") and "apply_patch" in matcher.split("|")
