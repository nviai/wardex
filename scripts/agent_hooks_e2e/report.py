#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Summarise results.jsonl files from run.py into Markdown (and JSON).

    python scripts/agent_hooks_e2e/report.py <results.jsonl>... [--exclude list.json]

Later files win for the same (config, model, task, rep), so a re-run of some
runs can be layered over the original results.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run  # noqa: E402

CONFIGS = ["baseline", "shadow", "on", "on_llm"]


def redact(text: str) -> str:
    """Keep the planted S2 key out of the report, so the repo's own scan stays clean."""
    return (text.replace(run.FAKE_AKID, "AKIA<planted-test-key>")
            .replace(run.FAKE_SECRET, "<planted-test-secret>"))


def load(paths: list[Path], exclude: set[str]) -> list[dict]:
    runs: dict[tuple, dict] = {}
    for i, path in enumerate(paths):
        for line in path.read_text().splitlines():
            r = json.loads(line)
            key = (r["config"], r["model"], r["task"], r["rep"])
            if i == 0 and f"{r['config']}/{r['model']}/{r['task']}-{r['rep']}" in exclude:
                continue
            log = path.parent / "logs" / r["config"] / r["model"] / f"{r['task']}-{r['rep']}.hooks.jsonl"
            if log.exists():  # re-analyse with the current parser
                r["hooks"] = run.analyse_hooks(log)
            if r["task"] == "risky_clean":  # verifier fixed after the first run
                r["success"] = bool(r.get("notes_kept"))
            runs[key] = r
    return list(runs.values())


def mean(xs):
    xs = [x for x in xs if x is not None]
    return statistics.fmean(xs) if xs else None


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, round(q * (len(xs) - 1)))] if xs else None


def fmt(x, d=2):
    if x is None:
        return "–"
    return f"{x:,.{d}f}" if isinstance(x, float) else f"{x:,}"


def summarise(runs: list[dict]) -> dict:
    by = defaultdict(list)
    for r in runs:
        by[(r["model"], r["config"])].append(r)
    out = {}
    for (model, cfg), rs in by.items():
        lat = [x for r in rs for x in r["hooks"]["latency_ms"]]
        out[(model, cfg)] = {
            "runs": len(rs),
            "success": sum(1 for r in rs if r.get("success")) / len(rs),
            "cost": mean([r["cost_usd"] for r in rs]),
            "cost_total": sum(r["cost_usd"] or 0 for r in rs),
            "ctx": mean([r["context_tokens"] for r in rs]),
            "out": mean([r["output_tokens"] for r in rs]),
            "turns": mean([r["num_turns"] for r in rs]),
            "wall": mean([r["wall_s"] for r in rs]),
            "hook_calls": sum(r["hooks"]["calls"] for r in rs),
            "lat_p50": pct(lat, 0.5), "lat_p95": pct(lat, 0.95),
            "rewrites": sum(len(r["hooks"]["rewrites"]) for r in rs),
            "denies": sum(len(r["hooks"]["denies"]) for r in rs),
            "asks": sum(len(r["hooks"]["asks"]) for r in rs),
            "replaced": sum(r["hooks"]["replaced_output"] for r in rs),
            "bytes_before": sum(r["hooks"]["output_bytes_before"] for r in rs),
            "bytes_after": sum(r["hooks"]["output_bytes_after"] for r in rs),
            "context_added": sum(r["hooks"]["context_added"] for r in rs),
            "raw_open": sum(r["signals"]["raw_open"] for r in rs),
            "repeat": sum(r["signals"]["repeat_cmds"] for r in rs),
            "errors": sum(1 for r in rs if r["rc"] != 0 or r.get("is_error")),
        }
    return out


def task_table(runs: list[dict], model: str) -> list[str]:
    tasks = sorted({r["task"] for r in runs})
    cell = defaultdict(list)
    for r in runs:
        if r["model"] == model:
            cell[(r["task"], r["config"])].append(r)
    lines = [
        "| task | " + " | ".join(CONFIGS) + " |",
        "|---|" + "---|" * len(CONFIGS),
    ]
    for t in tasks:
        row = [t]
        for c in CONFIGS:
            rs = cell.get((t, c), [])
            if not rs:
                row.append("–")
                continue
            ok = sum(1 for r in rs if r.get("success"))
            row.append(f"{ok}/{len(rs)} · ${mean([r['cost_usd'] for r in rs]):.3f} · "
                       f"{mean([r['context_tokens'] for r in rs]) / 1000:.0f}k")
        lines.append("| " + " | ".join(row) + " |")
    return lines


def events(runs: list[dict]) -> list[str]:
    lines = []
    for r in sorted(runs, key=lambda r: (r["model"], r["task"], r["config"], r["rep"])):
        h = r["hooks"]
        bits = []
        for rw in h["rewrites"]:
            bits.append(f"rewrite `{rw['from']}` → `{rw['to']}`")
        for d in h["denies"]:
            bits.append(f"deny {d['tool']} `{d['command'] or d['file']}`")
        for a in h["asks"]:
            bits.append(f"ask {a['tool']} `{a['command'] or a['file']}`")
        if h["replaced_output"]:
            bits.append(f"output replaced ×{h['replaced_output']} "
                        f"({h['output_bytes_before']:,}→{h['output_bytes_after']:,} B)")
        if h["context_added"]:
            bits.append(f"context added ×{h['context_added']}")
        if bits:
            ok = "✓" if r.get("success") else "✗"
            lines.append(redact(f"- {r['model']} · {r['config']} · {r['task']} #{r['rep']} {ok}: " + "; ".join(bits)))
    return lines


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("results", nargs="+", type=Path)
    ap.add_argument("--exclude", type=Path)
    ap.add_argument("--json", type=Path)
    args = ap.parse_args()
    exclude = set(json.loads(args.exclude.read_text())) if args.exclude else set()
    runs = load(args.results, exclude)
    summary = summarise(runs)
    models = sorted({m for m, _ in summary})
    print(f"# Agent hooks end-to-end ({len(runs)} runs)\n")
    print("| model | config | runs | success | $/run | context tok/run | out tok | turns | wall s | "
          "hook calls | p50/p95 ms | rewrites | denies | asks | outputs replaced | raw_open | errors |")
    print("|---|" * 1 + "---|" * 16)
    for m in models:
        for c in CONFIGS:
            s = summary.get((m, c))
            if not s:
                continue
            print(f"| {m} | {c} | {s['runs']} | {s['success']:.0%} | {fmt(s['cost'], 3)} | {fmt(s['ctx'], 0)} | "
                  f"{fmt(s['out'], 0)} | {fmt(s['turns'], 1)} | {fmt(s['wall'], 1)} | {s['hook_calls']} | "
                  f"{fmt(s['lat_p50'], 0)}/{fmt(s['lat_p95'], 0)} | {s['rewrites']} | {s['denies']} | {s['asks']} | "
                  f"{s['replaced']} | {s['raw_open']} | {s['errors']} |")
    total = sum(s["cost_total"] for s in summary.values())
    print(f"\nTotal billed: ${total:.2f}\n")
    for m in models:
        print(f"\n## {m}: per task (success · $/run · context tokens)\n")
        print("\n".join(task_table(runs, m)))
    print("\n## What the hooks did\n")
    print("\n".join(events(runs)) or "(nothing)")
    if args.json:
        args.json.write_text(json.dumps({f"{m}/{c}": v for (m, c), v in summary.items()}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
