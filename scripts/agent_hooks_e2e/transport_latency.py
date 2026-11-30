# SPDX-License-Identifier: Apache-2.0
"""Per-call latency of each hook transport against a running Wardex server.

Measures what the agent waits for on one hook call, from spawn (or request)
to reply, for:

- ``python``: the old ``wardex hook`` Python shim, as the agent spawns it
  (reads Wardex settings, then HTTP); installs no longer use it (only without
  curl), it is kept here as the reference;
- ``sh+curl``: the ``wardex-hook`` shim that ``wardex hooks install`` writes;
- ``http``: one POST on a fresh connection with the hook token, which is what
  a Claude Code ``type: "http"`` hook sends (Claude Code's own client may
  reuse connections, so this is an upper bound for the transport part).

Installs into a throwaway HOME, never into ~/.claude or ~/.codex, with the
shim in that HOME too (the server's ``<base>/hooks/`` is left alone)::

    WARDEX_BASE_PATH=<base of the running server> \\
        python scripts/agent_hooks_e2e/transport_latency.py [-n 200]
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bench_hooks import bench_runtime  # noqa: E402

from wardex.agent_hooks import install  # noqa: E402
from wardex.agent_hooks.config import HOOK_TOKEN_HEADER, load_hook_token  # noqa: E402

PAYLOADS = {
    "PreToolUse Bash": ("pre-tool-use", {
        "hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": "bench",
        "tool_input": {"command": "git status"}, "cwd": "/tmp", "permission_mode": "default"}),
    "PostToolUse Bash (small)": ("post-tool-use", {
        "hook_event_name": "PostToolUse", "tool_name": "Bash", "session_id": "bench",
        "tool_input": {"command": "ls"}, "cwd": "/tmp",
        "tool_response": {"stdout": "a\nb\nc\n", "stderr": "", "interrupted": False}}),
}  # fmt: skip


def pct(samples: list[float], q: float) -> float:
    s = sorted(samples)
    return s[min(len(s) - 1, int(len(s) * q))]


def time_spawn(argv: list[str], body: str, n: int, env: dict) -> list[float]:
    out = []
    for i in range(n + 5):
        t = time.perf_counter()
        proc = subprocess.run(argv, input=body, capture_output=True, text=True, env=env)
        if proc.returncode != 0:
            raise SystemExit(f"{argv[0]} exited {proc.returncode}: {proc.stderr}")
        if i >= 5:  # warm-up
            out.append((time.perf_counter() - t) * 1000)
    return out


def time_http(url: str, token: str, body: str, n: int) -> list[float]:
    parsed = urllib.parse.urlsplit(url)
    data = body.encode()
    headers = {"Content-Type": "application/json", HOOK_TOKEN_HEADER: token}
    out = []
    for i in range(n + 5):
        t = time.perf_counter()
        conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=10)
        conn.request("POST", parsed.path, body=data, headers=headers)
        resp = conn.getresponse()
        resp.read()
        conn.close()
        if resp.status != 200:
            raise SystemExit(f"http {resp.status}")
        if i >= 5:
            out.append((time.perf_counter() - t) * 1000)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("-n", type=int, default=200)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as home:
        runtime = bench_runtime(Path(home) / "hooks")
        env = {**os.environ, "HOME": home}
        os.environ["HOME"] = home  # install.config_path() follows HOME
        install.install("claude", runtime)
        token = load_hook_token(runtime.base_path) or ""
        hooks = json.loads((Path(home) / ".claude/settings.json").read_text())["hooks"]
        http_url = hooks["PostToolUse"][0]["hooks"][0]["url"]
        shim = str(runtime.shim_path)
        python = [sys.executable, "-m", "wardex.cli"]
        results: dict[str, dict] = {}
        for name, (slug, payload) in PAYLOADS.items():
            body = json.dumps(payload)
            row = {
                "python": time_spawn([*python, "hook", slug, "--agent", "claude"], body, args.n // 4, env),
                "sh+curl": time_spawn([shim, "hook", slug, "--agent", "claude"], body, args.n, env),
                "http": time_http(http_url.replace("post-tool-use", slug), token, body, args.n),
            }  # fmt: skip
            results[name] = {
                k: {"n": len(v), "p50_ms": round(pct(v, 0.5), 2), "p95_ms": round(pct(v, 0.95), 2)}
                for k, v in row.items()
            }  # fmt: skip
    if args.json:
        print(json.dumps(results, indent=2))
        return 0
    print(f"{'payload':26} {'transport':9} {'n':>4} {'p50 ms':>8} {'p95 ms':>8}")
    for name, row in results.items():
        for transport, r in row.items():
            print(f"{name:26} {transport:9} {r['n']:>4} {r['p50_ms']:>8} {r['p95_ms']:>8}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
