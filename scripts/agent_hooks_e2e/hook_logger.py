# SPDX-License-Identifier: Apache-2.0
"""Transparent wrapper around a command hook (the ``wardex-hook`` shim, or
``wardex hook`` without curl): forwards stdin/stdout/exit code unchanged and
appends one JSON line per call to ``$BENCH_HOOK_LOG``.

Usage (as a Claude Code command hook): hook_logger.py <argv of the real hook...>

Http hooks are logged by the proxy in ``bench_hooks.py`` with the same
``log_entry`` format, so ``run.py analyse_hooks`` reads both.
"""

import json
import os
import subprocess
import sys
import time


def log_entry(
    payload: bytes, reply: bytes, exit_code: int, latency_ms: float, transport: str
) -> dict:
    """One log line: what the agent sent, what the hook answered, how long."""
    try:
        req = json.loads(payload or b"{}")
    except ValueError:
        req = {}
    if not isinstance(req, dict):
        req = {}
    try:
        resp = json.loads(reply or b"{}")
    except ValueError:
        resp = {"_raw": reply.decode(errors="replace")[:500]}
    tool_input = req.get("tool_input") or {}
    resp_text = json.dumps(resp)
    return {
        "ts": time.time(),
        "transport": transport,
        "event": req.get("hook_event_name"),
        "tool": req.get("tool_name"),
        "command": tool_input.get("command") if isinstance(tool_input, dict) else None,
        "file_path": tool_input.get("file_path") if isinstance(tool_input, dict) else None,
        "tool_response_bytes": len(json.dumps(req["tool_response"])) if "tool_response" in req else None,
        "response_bytes": len(reply),
        "response": resp if len(resp_text) < 4000 else {"_truncated": resp_text[:4000]},
        "exit": exit_code,
        "latency_ms": round(latency_ms, 2),
    }  # fmt: skip


def append_log(path: str | None, entry: dict) -> None:
    if not path:
        return
    with open(path, "a") as fh:
        fh.write(json.dumps(entry) + "\n")


def main() -> int:
    payload = sys.stdin.buffer.read()
    t0 = time.perf_counter()
    proc = subprocess.run(sys.argv[1:], input=payload, capture_output=True)
    ms = (time.perf_counter() - t0) * 1000
    sys.stdout.buffer.write(proc.stdout)
    sys.stderr.buffer.write(proc.stderr)
    append_log(
        os.environ.get("BENCH_HOOK_LOG"),
        log_entry(payload, proc.stdout, proc.returncode, ms, "command"),
    )
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())
