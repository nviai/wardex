# SPDX-License-Identifier: Apache-2.0
"""Transparent wrapper around ``nmlx hook``: forwards stdin/stdout/exit code
unchanged and appends one JSON line per call to ``$BENCH_HOOK_LOG``.

Usage (as a Claude Code command hook): hook_logger.py <argv of the real hook...>
"""

import json
import os
import subprocess
import sys
import time


def main() -> int:
    payload = sys.stdin.buffer.read()
    t0 = time.perf_counter()
    proc = subprocess.run(sys.argv[1:], input=payload, capture_output=True)
    ms = (time.perf_counter() - t0) * 1000
    sys.stdout.buffer.write(proc.stdout)
    sys.stderr.buffer.write(proc.stderr)
    log = os.environ.get("BENCH_HOOK_LOG")
    if log:
        try:
            req = json.loads(payload or b"{}")
        except ValueError:
            req = {}
        try:
            resp = json.loads(proc.stdout or b"{}")
        except ValueError:
            resp = {"_raw": proc.stdout.decode(errors="replace")[:500]}
        tool_input = req.get("tool_input") or {}
        resp_text = json.dumps(resp)
        entry = {
            "ts": time.time(),
            "event": req.get("hook_event_name"),
            "tool": req.get("tool_name"),
            "command": tool_input.get("command") if isinstance(tool_input, dict) else None,
            "file_path": tool_input.get("file_path") if isinstance(tool_input, dict) else None,
            "tool_response_bytes": len(json.dumps(req["tool_response"])) if "tool_response" in req else None,
            "response_bytes": len(proc.stdout),
            "response": resp if len(resp_text) < 4000 else {"_truncated": resp_text[:4000]},
            "exit": proc.returncode,
            "latency_ms": round(ms, 2),
        }
        with open(log, "a") as fh:
            fh.write(json.dumps(entry) + "\n")
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())
