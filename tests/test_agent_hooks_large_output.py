# SPDX-License-Identifier: Apache-2.0
"""T2/T3 vs Bash output that Claude Code saved to a file itself.

Above BASH_MAX_OUTPUT_LENGTH (30,000 characters by default) Claude Code
2.1.332 copies the whole output to its tool-results folder and sends the
PostToolUse hook a tool_response whose ``stdout`` holds only the first
~30,000 characters (plus, with ``stdoutHoldsOutputEnd``, a cut marker and
the last lines), with ``persistedOutputPath`` / ``persistedOutputSize``.
The model sees a 2 KB preview of that ``stdout``. The hooks must leave such
an output alone (and record why) instead of compressing a partial log.
"""

from __future__ import annotations

import json

import pytest

from wardex.agent_hooks import rules
from wardex.agent_hooks.config import AgentHooksSettings
from wardex.agent_hooks.dispatcher import Dispatcher

# Claude Code's constants (2.1.332): BASH_MAX_OUTPUT_LENGTH default and the
# marker it puts between the head and the end of a persisted output.
BASH_MAX_OUTPUT = 30_000
CUT_MARKER = " [… output cut here; the full output was saved to a file …] "
END_CHARS = 1_500


def build_log(total_bytes: int = 150_000) -> str:
    """A noisy ./build.sh log: progress, compiler chatter, a few warnings,
    an error at the end."""
    lines, i = [], 0
    while sum(len(x) + 1 for x in lines) < total_bytes:
        pct = min(99, i * 100 // 2400)
        lines.append(
            f"[{pct:3d}%] Building C object src/CMakeFiles/core.dir/mod_{i:04d}.c.o"
        )
        lines.append(
            f"  cc -O2 -Wall -Iinclude -c src/mod_{i:04d}.c -o build/mod_{i:04d}.o"
        )
        if i % 400 == 17:
            lines.append(
                f"src/mod_{i:04d}.c:42:7: warning: unused variable 'tmp' [-Wunused-variable]"
            )
        i += 1
    lines.append("src/link.c:9:1: error: undefined reference to 'core_init'")
    lines.append("make: *** [Makefile:12: all] Error 1")
    return "\n".join(lines) + "\n"


def persisted_response(full: str, with_end: bool = False) -> dict:
    """tool_response as Claude Code sends it for a persisted Bash output.

    Without ``with_end`` it matches a real ``claude -p`` run (2.1.332, a
    150,076-byte ./build.sh log): ``stdout`` was the first 29,999 characters
    and there was no ``stdoutHoldsOutputEnd``. ``with_end`` is the variant
    where Claude Code appends a cut marker and the last lines.
    """
    response = {
        "stdout": full[: BASH_MAX_OUTPUT - 1],
        "stderr": "",
        "interrupted": False,
        "isImage": False,
        "noOutputExpected": False,
        "persistedOutputPath": "/Users/u/.claude/projects/-repo/s1/tool-results/bw5a9wggi.txt",
        "persistedOutputSize": len(full.encode()),
    }
    if with_end:
        head = full[: BASH_MAX_OUTPUT - len(CUT_MARKER) - END_CHARS]
        end = full[-END_CHARS:].split("\n", 1)[1]
        response["stdout"] = head + CUT_MARKER + end
        response["stdoutHoldsOutputEnd"] = True
    return response


def _post(command, response, tool_use_id="toolu_01"):
    return {
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "tool_response": response,
        "tool_use_id": tool_use_id,
        "session_id": "s1",
        "cwd": "/repo",
    }


def _settings(**modes):
    return AgentHooksSettings.from_dict(
        {"enabled": True, "features": {k: {"mode": v} for k, v in modes.items()}}
    )


def test_payload_is_realistic():
    full = build_log()
    response = persisted_response(full)
    assert len(full) >= 150_000
    assert len(response["stdout"]) <= BASH_MAX_OUTPUT
    # Big enough that T2 would otherwise fire, from a non-content command.
    assert rules.estimate_tokens(response["stdout"]) > 4000
    assert not rules.is_content_command("./build.sh")
    assert rules.output_persisted(response)
    assert not rules.output_persisted({"stdout": full, "stderr": ""})
    assert not rules.output_persisted("text")


@pytest.mark.parametrize("with_end", [False, True])
def test_persisted_output_is_left_alone(tmp_path, with_end):
    response = persisted_response(build_log(), with_end)
    d = Dispatcher(tmp_path)
    result = d.dispatch(
        "claude_code", "PostToolUse", _post("./build.sh", response),
        _settings(output_compress="on"), transport="http",
    )  # fmt: skip
    assert result.response == {}
    assert [(r.feature, r.mode, r.decision) for r in result.records] == [
        ("output_compress", "on", "persisted")
    ]
    # No partial copy in hooks/raw: the full log is Claude Code's file.
    assert not d.raw_dir.exists() or not any(d.raw_dir.rglob("*.log"))


def test_persisted_test_log_is_not_summarized(tmp_path):
    log = "".join(f"tests/test_a.py::test_{i} PASSED\n" for i in range(4000))
    response = persisted_response(log + "===== 1 failed, 3999 passed in 9.1s =====\n")
    result = Dispatcher(tmp_path).dispatch(
        "claude_code", "PostToolUse", _post("pytest -v", response),
        _settings(output_compress="on", test_summary="on"), transport="http",
    )  # fmt: skip
    assert result.response == {}
    assert {(r.feature, r.decision) for r in result.records} == {
        ("test_summary", "persisted"),
        ("output_compress", "persisted"),
    }


def test_persisted_output_with_features_off_records_nothing(tmp_path):
    result = Dispatcher(tmp_path).dispatch(
        "claude_code", "PostToolUse", _post("./build.sh", persisted_response(build_log())),
        _settings(output_compress="off"), transport="http",
    )  # fmt: skip
    assert result.response == {} and result.records == []


def test_large_inline_output_still_compressed(tmp_path):
    # Under BASH_MAX_OUTPUT_LENGTH the model gets the whole output inline, so
    # T2 still applies (the 22 KB ./build.sh case of proposal §10.4).
    full = build_log(28_000)
    response = {"stdout": full, "stderr": "", "interrupted": False, "isImage": False}
    result = Dispatcher(tmp_path).dispatch(
        "claude_code", "PostToolUse", _post("./build.sh", response),
        _settings(output_compress="on"), transport="http",
    )  # fmt: skip
    out = result.response["hookSpecificOutput"]["updatedToolOutput"]
    assert len(out["stdout"]) < len(full) / 2
    assert "error: undefined reference" in out["stdout"]
    assert "persistedOutputPath" not in out
    assert result.records[0].decision == "compress"


def test_http_route_with_persisted_payload(tmp_path, monkeypatch):
    """Same payload through POST /v1/hooks/claude/post-tool-use."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from wardex.agent_hooks import AgentHooksService
    from wardex.api import hooks_routes

    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "agent_hooks.json").write_text(
        json.dumps({"enabled": True, "features": {"output_compress": {"mode": "on"}}})
    )
    svc = AgentHooksService(tmp_path)
    app = FastAPI()
    app.include_router(hooks_routes.event_router)
    hooks_routes.set_service_getter(lambda: svc)
    try:
        with TestClient(app) as c:
            body = _post("./build.sh", persisted_response(build_log()))
            r = c.post("/v1/hooks/claude/post-tool-use", json=body)
            assert r.status_code == 200 and r.json() == {}
    finally:
        hooks_routes.set_service_getter(None)
        svc.close()
