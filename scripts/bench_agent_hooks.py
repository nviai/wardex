#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Measure agent hooks on real command output from this repository.

Runs real commands (git, pytest, compileall) in the repo, then reports:

* T1 cmd_rewrite: tokens of the original vs rewritten command, and whether
  the signal (failing test ids, summary line, changed paths) survived.
* T2 output_compress: tokens before/after with the default config, and the
  share of signal lines (errors, failures, summaries) kept.
* T4 read_guard: which tracked files a full Read would be denied or limited.
* Latency: in-process dispatch, HTTP round trip and the ``wardex hook`` shim.

Tokens are estimated as UTF-8 bytes / 4. Usage:

    python scripts/bench_agent_hooks.py [--url http://127.0.0.1:8765] [--out r.json]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from wardex.agent_hooks import rules
from wardex.agent_hooks.config import FEATURE_DEFAULTS, AgentHooksSettings
from wardex.agent_hooks.dispatcher import Dispatcher

REPO = Path(__file__).resolve().parents[1]
FAIL_TEST = """import pytest


@pytest.mark.parametrize("i", range(150))
def test_status_transition(i):
    assert i != 97, f"transition {i} should be rejected with 409"
"""
SUMMARY = re.compile(r"\d+ (passed|failed)")


def tok(*parts: str) -> int:
    return sum(rules.estimate_tokens(p) for p in parts)


def run(cmd: str) -> tuple[str, str, int]:
    env = {**os.environ, "PATH": f"{Path(sys.executable).parent}:{os.environ['PATH']}"}
    env.pop("FORCE_COLOR", None)
    proc = subprocess.run(
        cmd, shell=True, cwd=REPO, capture_output=True, text=True, env=env
    )  # noqa: S602 - fixed benchmark commands
    return proc.stdout, proc.stderr, proc.returncode


def pct(samples: list[float], q: float) -> float:
    s = sorted(samples)
    return s[min(len(s) - 1, round(q * (len(s) - 1)))]


def signal_lines(text: str) -> list[str]:
    lines = [ln.rstrip() for ln in rules._ANSI.sub("", text).splitlines()]
    return [ln for ln in lines if ln.strip() and rules._SIGNAL.search(ln)]


# ---------------------------------------------------------------- T1


def bench_rewrite(fail_file: str) -> list[dict]:
    cases = [
        ("git status", "paths"),
        ("git log", "recent"),
        ("pytest tests/test_settings.py tests/test_usage_history.py", "pytest"),
        (f"pytest {fail_file} tests/test_settings.py", "pytest"),
        ("python -m pytest tests/test_agent_hooks.py", "pytest"),
        # Same suites with pytest's stock verbosity (this repo's pytest.ini
        # adds -v, which inflates the savings above).
        (
            "pytest -o addopts= tests/test_settings.py tests/test_usage_history.py",
            "pytest",
        ),
        (f"pytest -o addopts= {fail_file} tests/test_settings.py", "pytest"),
    ]
    out = []
    for cmd, check in cases:
        new_cmd, rule = rules.rewrite_command(cmd)
        o1, e1, _ = run(cmd)
        o2, e2, _ = run(new_cmd)
        before, after = tok(o1, e1), tok(o2, e2)
        if check == "paths":
            # Ground truth from porcelain output; the short form must keep all.
            truth = {ln[3:] for ln in run("git status --porcelain")[0].splitlines()}
            kept = all(path in o2 for path in truth)
            note = f"all {len(truth)} changed paths kept" if kept else "paths lost"
        elif check == "recent":
            hashes = re.findall(r"^commit ([0-9a-f]{7})", o1, re.M)
            kept = all(h in o2 for h in hashes[:30])
            note = f"30 newest of {len(hashes)} commits kept (older history dropped by design)"
        else:
            fails1 = set(re.findall(r"FAILED (\S+)", o1))
            fails2 = set(re.findall(r"FAILED (\S+)", o2))
            kept = fails1 <= fails2 and bool(SUMMARY.search(o2))
            note = (
                f"{len(fails1)} failing ids + summary kept" if kept else "signal lost"
            )
        out.append(
            {"command": cmd, "rewritten": new_cmd, "rule": rule, "tokens_before": before,
             "tokens_after": after, "saved": 1 - after / before if before else 0,
             "signal_kept": kept, "note": note}
        )  # fmt: skip
    return out


# ---------------------------------------------------------------- T2


def bench_compress(fail_file: str) -> list[dict]:
    config = FEATURE_DEFAULTS["output_compress"]
    cases = [
        "pytest -v tests/test_settings.py tests/test_usage_history.py tests/test_cli.py",
        f"pytest -v {fail_file} tests/test_settings.py",
        f"pytest {fail_file}",
        "python -m compileall -f wardex",
        "git log --stat -n 100",
        "ls -laR wardex",
    ]
    out = []
    for cmd in cases:
        stdout, stderr, _ = run(cmd)
        resp = {
            "stdout": stdout,
            "stderr": stderr,
            "interrupted": False,
            "isImage": False,
        }
        before = tok(stdout, stderr)
        result = rules.compress_bash_output(resp, cmd, config)
        if result is None:
            reason = (
                "content command, never compressed"
                if rules.is_content_command(cmd)
                else (
                    f"below {config['threshold_tokens']:,}-token threshold"
                    if before < config["threshold_tokens"]
                    else "cut < 10%, left alone"
                )
            )
            out.append({"command": cmd, "tokens_before": before, "tokens_after": before,
                        "saved": 0.0, "applied": False, "reason": reason})  # fmt: skip
            continue
        compressed = result.stdout + "\n" + result.stderr
        signals = signal_lines(stdout + "\n" + stderr)
        kept = sum(1 for ln in set(signals) if ln.strip() in compressed)
        last = [ln for ln in stdout.splitlines() if ln.strip()][-1:] or [""]
        out.append(
            {"command": cmd, "tokens_before": before, "tokens_after": result.tokens_after,
             "saved": 1 - result.tokens_after / before, "applied": True,
             "signal_lines": len(set(signals)), "signal_kept": kept,
             "last_line_kept": last[0].strip() in compressed}
        )  # fmt: skip
    return out


# ---------------------------------------------------------------- T4


def bench_read_guard() -> dict:
    config = FEATURE_DEFAULTS["read_guard"]
    files = subprocess.run(
        ["git", "ls-files"], cwd=REPO, capture_output=True, text=True
    ).stdout.split()
    hits = []
    total_tokens = 0
    for rel in files:
        path = REPO / rel
        try:
            total_tokens += (path.stat().st_size + 3) // 4
        except OSError:
            continue
        d = rules.check_read({"file_path": str(path)}, config)
        if d:
            hits.append({"file": rel, "tokens": d.tokens, "action": d.action,
                         "kind": "path rule" if "is a" in d.reason else "size"})  # fmt: skip
    hits.sort(key=lambda h: -h["tokens"])
    return {
        "tracked_files": len(files),
        "tracked_tokens": total_tokens,
        "flagged": len(hits),
        "flagged_tokens": sum(h["tokens"] for h in hits),
        "by_kind": {
            k: sum(1 for h in hits if h["kind"] == k) for k in ("path rule", "size")
        },
        "source_files_over_limit": sum(
            1
            for h in hits
            if h["kind"] == "size"
            and h["file"].endswith((".py", ".swift", ".js", ".ts"))
        ),
        "top": hits[:12],
    }


# ---------------------------------------------------------------- latency


def _payloads(big_output: str) -> dict[str, tuple[str, dict]]:
    return {
        "PreToolUse Bash (rewrite)": ("PreToolUse", {
            "hook_event_name": "PreToolUse", "tool_name": "Bash",
            "tool_input": {"command": "git status"}, "session_id": "bench"}),
        f"PostToolUse Bash (compress ~{rules.estimate_tokens(big_output):,} tok)": ("PostToolUse", {
            "hook_event_name": "PostToolUse", "tool_name": "Bash", "session_id": "bench",
            "tool_input": {"command": "pytest -v"}, "tool_use_id": "bench",
            "tool_response": {"stdout": big_output, "stderr": "", "interrupted": False, "isImage": False}}),
        "PreToolUse Read (guard)": ("PreToolUse", {
            "hook_event_name": "PreToolUse", "tool_name": "Read",
            "tool_input": {"file_path": str(REPO / "wardex/server.py")}}),
    }  # fmt: skip


def bench_latency(big_output: str, url: str | None, raw_dir: Path) -> dict:
    settings = AgentHooksSettings.from_dict(
        {"enabled": True, "features": {n: {"mode": "on"} for n in FEATURE_DEFAULTS}}
    )
    dispatcher = Dispatcher(raw_dir)
    result: dict[str, dict] = {}
    for name, (event, payload) in _payloads(big_output).items():
        n = 300 if "compress" in name else 2000
        samples = []
        for _ in range(n):
            t = time.perf_counter()
            dispatcher.dispatch(
                "claude_code", event, payload, settings, transport="command"
            )
            samples.append((time.perf_counter() - t) * 1000)
        entry = {
            "in_process_p50_ms": pct(samples, 0.5),
            "in_process_p95_ms": pct(samples, 0.95),
        }
        if url:
            slug = "pre-tool-use" if event == "PreToolUse" else "post-tool-use"
            body = json.dumps(payload).encode()
            http = []
            for _ in range(100 if "compress" in name else 300):
                req = urllib.request.Request(
                    f"{url}/v1/hooks/claude/{slug}?transport=command", data=body,
                    headers={"Content-Type": "application/json"}, method="POST")  # fmt: skip
                t = time.perf_counter()
                with urllib.request.urlopen(req, timeout=10) as r:
                    r.read()
                http.append((time.perf_counter() - t) * 1000)
            entry.update(http_p50_ms=pct(http, 0.5), http_p95_ms=pct(http, 0.95))
        result[name] = entry
    if url:
        payload = json.dumps(_payloads("")["PreToolUse Bash (rewrite)"][1])
        shim = []
        for _ in range(30):
            t = time.perf_counter()
            subprocess.run(
                [sys.executable, "-m", "wardex.cli", "hook", "pre-tool-use", "--agent", "codex",
                 "--url", url, "--api-key", ""],
                input=payload, capture_output=True, text=True, check=True,
            )  # fmt: skip
            shim.append((time.perf_counter() - t) * 1000)
        result["wardex hook shim (process + HTTP)"] = {
            "p50_ms": pct(shim, 0.5),
            "p95_ms": pct(shim, 0.95),
        }
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--url", help="Running Wardex server for HTTP/shim latency")
    parser.add_argument("--out", help="Write raw results as JSON")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as tmp:
        fail_file = str(Path(tmp) / "test_bench_failure.py")
        Path(fail_file).write_text(FAIL_TEST)
        report = {
            "rewrite": bench_rewrite(fail_file),
            "compress": bench_compress(fail_file),
            "read_guard": bench_read_guard(),
        }
        big, _, _ = run(f"pytest -v {fail_file} tests/test_settings.py")
        report["latency"] = bench_latency(big, args.url, Path(tmp) / "raw")
    report["meta"] = {
        "commit": subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=REPO,
                                 capture_output=True, text=True).stdout.strip(),
        "python": sys.version.split()[0], "tokens": "utf-8 bytes / 4",
    }  # fmt: skip
    if args.out:
        Path(args.out).write_text(json.dumps(report, indent=2))

    print("\n## T1 cmd_rewrite")
    for r in report["rewrite"]:
        print(f"- `{r['command']}` → `{r['rewritten']}`: {r['tokens_before']:,} → "
              f"{r['tokens_after']:,} tok ({r['saved']:.0%} saved) · {r['note']}")  # fmt: skip
    print("\n## T2 output_compress")
    for r in report["compress"]:
        if r["applied"]:
            print(f"- `{r['command']}`: {r['tokens_before']:,} → {r['tokens_after']:,} tok "
                  f"({r['saved']:.0%} saved) · signal lines kept {r['signal_kept']}/{r['signal_lines']}"
                  f" · last line kept: {r['last_line_kept']}")  # fmt: skip
        else:
            print(
                f"- `{r['command']}`: {r['tokens_before']:,} tok · not applied ({r['reason']})"
            )
    g = report["read_guard"]
    print(f"\n## T4 read_guard\n- {g['flagged']} of {g['tracked_files']} tracked files flagged "
          f"({g['flagged_tokens']:,} of {g['tracked_tokens']:,} tok) · {g['by_kind']} · "
          f"source files over limit: {g['source_files_over_limit']}")  # fmt: skip
    for h in g["top"]:
        print(f"  - {h['file']}: ~{h['tokens']:,} tok · {h['kind']}")
    print("\n## Latency (ms)")
    for name, v in report["latency"].items():
        print(f"- {name}: " + ", ".join(f"{k}={val:.2f}" for k, val in v.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
