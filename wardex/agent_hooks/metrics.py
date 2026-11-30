# SPDX-License-Identifier: Apache-2.0
"""Local hook metrics: hourly aggregates in ``<base_path>/hooks.sqlite3``.

Only counts, estimated token totals and latency are stored in ``hook_events``.
Commands, paths, file contents and tool output never enter it. The optional
``hook_samples`` table (``store_samples``, off by default) holds the small
redacted sample dicts the dispatcher builds, capped per feature.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS hook_events (
    hour INTEGER NOT NULL,
    feature TEXT NOT NULL,
    agent TEXT NOT NULL,
    mode TEXT NOT NULL,
    decision TEXT NOT NULL,
    events INTEGER NOT NULL DEFAULT 0,
    tokens_before INTEGER NOT NULL DEFAULT 0,
    tokens_after INTEGER NOT NULL DEFAULT 0,
    latency_ms REAL NOT NULL DEFAULT 0,
    latency_max_ms REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (hour, feature, agent, mode, decision)
)
"""

_SAMPLES_SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS hook_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    feature TEXT NOT NULL,
    agent TEXT NOT NULL,
    mode TEXT NOT NULL,
    decision TEXT NOT NULL,
    sample TEXT NOT NULL,
    flag TEXT
)
""",
    "CREATE INDEX IF NOT EXISTS hook_samples_feature ON hook_samples (feature, id)",
)

# Most recent samples kept per feature.
SAMPLES_PER_FEATURE = 500

FLAG_KINDS = ("wrong_block", "wrong_allow", "helpful")

_UPSERT = """
INSERT INTO hook_events
    (hour, feature, agent, mode, decision, events, tokens_before, tokens_after,
     latency_ms, latency_max_ms)
VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
ON CONFLICT (hour, feature, agent, mode, decision) DO UPDATE SET
    events = events + 1,
    tokens_before = tokens_before + excluded.tokens_before,
    tokens_after = tokens_after + excluded.tokens_after,
    latency_ms = latency_ms + excluded.latency_ms,
    latency_max_ms = MAX(latency_max_ms, excluded.latency_max_ms)
"""

# Decisions that count as "the feature acted" when computing savings.
APPLIED = {
    "rewrite",
    "compress",
    "deny",
    "add_limit",
    "ask",
    "warn",
    "notice",
    "dry_run",
    "summarize",
    "trim",
    "context",
}

# Rows that are follow-ups to an earlier event rather than a hook call.
_META_DECISIONS = {"override", "raw_open"}

# Feature groups for the shadow -> on thresholds (proposal 6.2).
TOKEN_FEATURES = (
    "cmd_rewrite",
    "output_compress",
    "test_summary",
    "read_guard",
    "mcp_trim",
)
SAFETY_FEATURES = ("bash_risk", "secret_scan", "generated_guard", "auto_dry_run")
LLM_FEATURES = ("rule_check", "diff_review")
CACHE_FEATURES = ("model_switch_guard", "resume_cache_notice")
ALL_FEATURES = TOKEN_FEATURES + SAFETY_FEATURES + LLM_FEATURES + CACHE_FEATURES

TOKENS_MIN_APPLIED = 20
TOKENS_MIN_SAVED_RATIO = 0.30
TOKENS_MAX_RERUN_RATE = 0.05
SAFETY_MIN_APPLIED = 200
SAFETY_MAX_FP_RATE = 0.02
LLM_MIN_FLAGGED = 10
LLM_MIN_HELPFUL_RATE = 0.70
LLM_MAX_P95_MS = 3000.0
RULES_MAX_P95_MS = 50.0
MAX_ERROR_RATE = 0.005

# Benefit accounting defaults (proposal 6.3); every one is a query parameter.
BENEFIT_DEFAULTS = {
    "turns_remaining": 20,
    "cache_write_usd_per_mtok": 5.0,
    "cache_read_usd_per_mtok": 0.20,
    "prefill_tok_per_s": 3000.0,
}


class HookMetrics:
    """Thread-safe recorder. Writes are tiny and happen off the event loop."""

    def __init__(self, path: Path, *, retention_days: int = 90):
        self.path = path
        self._lock = threading.Lock()
        self._latency: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=2000))
        self.retention_days = retention_days
        self._pruned_hour = 0
        self.available = False
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(path), check_same_thread=False)
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute(_SCHEMA)
            for statement in _SAMPLES_SCHEMA:
                self._conn.execute(statement)
            self._prune(time.time())
            self._conn.commit()
            self.available = True
        except (OSError, sqlite3.Error):
            logger.warning("Agent hook metrics unavailable; hooks keep working")

    def _prune(self, now: float) -> None:
        """Drop rows past retention (caller holds the lock or is __init__)."""
        cutoff = int(now) - self.retention_days * 86400
        self._conn.execute("DELETE FROM hook_events WHERE hour < ?", (cutoff,))
        self._conn.execute("DELETE FROM hook_samples WHERE ts < ?", (cutoff,))
        self._pruned_hour = int(now) - int(now) % 3600

    def record(
        self,
        *,
        feature: str,
        agent: str,
        mode: str,
        decision: str,
        tokens_before: int = 0,
        tokens_after: int = 0,
        latency_ms: float = 0.0,
        now: float | None = None,
        track_latency: bool = True,
    ) -> None:
        now = time.time() if now is None else now
        hour = int(now) - int(now) % 3600
        with self._lock:
            if track_latency:
                self._latency[feature].append(latency_ms)
            if not self.available:
                return
            try:
                if hour != self._pruned_hour:
                    self._prune(now)
                self._conn.execute(
                    _UPSERT,
                    (hour, feature, agent, mode, decision, tokens_before,
                     tokens_after, latency_ms, latency_ms),
                )  # fmt: skip
                self._conn.commit()
            except sqlite3.Error:
                logger.debug("Failed to record hook metric", exc_info=True)

    def add_sample(
        self,
        *,
        feature: str,
        agent: str,
        mode: str,
        decision: str,
        sample: dict[str, Any],
        now: float | None = None,
    ) -> None:
        """Store one redacted sample, keeping the newest per feature."""
        now = time.time() if now is None else now
        try:
            text = json.dumps(sample, default=str, sort_keys=True)
        except (TypeError, ValueError):
            return
        with self._lock:
            if not self.available:
                return
            try:
                self._conn.execute(
                    "INSERT INTO hook_samples (ts, feature, agent, mode, decision, "
                    "sample) VALUES (?, ?, ?, ?, ?, ?)",
                    (now, feature, agent, mode, decision, text),
                )
                self._conn.execute(
                    "DELETE FROM hook_samples WHERE feature = ? AND id <= ("
                    "SELECT id FROM hook_samples WHERE feature = ? "
                    "ORDER BY id DESC LIMIT 1 OFFSET ?)",
                    (feature, feature, SAMPLES_PER_FEATURE),
                )
                self._conn.commit()
            except sqlite3.Error:
                logger.debug("Failed to store hook sample", exc_info=True)

    def samples(
        self, feature: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Newest samples first, optionally for one feature."""
        query = (
            "SELECT id, ts, feature, agent, mode, decision, sample, flag "
            "FROM hook_samples"
        )
        params: list[Any] = []
        if feature:
            query += " WHERE feature = ?"
            params.append(feature)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock:
            if not self.available:
                return []
            rows = self._conn.execute(query, params).fetchall()
        out = []
        for id_, ts, feat, agent, mode, decision, text, flag in rows:
            try:
                sample = json.loads(text)
            except ValueError:
                sample = {}
            out.append(
                {
                    "id": id_,
                    "ts": ts,
                    "feature": feat,
                    "agent": agent,
                    "mode": mode,
                    "decision": decision,
                    "sample": sample,
                    "flag": flag,
                }
            )
        return out

    def sample(self, sample_id: int) -> dict[str, Any] | None:
        with self._lock:
            if not self.available:
                return None
            row = self._conn.execute(
                "SELECT feature, agent, mode FROM hook_samples WHERE id = ?",
                (sample_id,),
            ).fetchone()
        if row is None:
            return None
        return {"feature": row[0], "agent": row[1], "mode": row[2]}

    def flag(
        self,
        *,
        feature: str,
        agent: str,
        mode: str,
        kind: str,
        sample_id: int | None = None,
        now: float | None = None,
    ) -> None:
        """Record a user verdict as decision ``flag_<kind>``."""
        if kind not in FLAG_KINDS:
            raise ValueError(f"kind must be one of {', '.join(FLAG_KINDS)}")
        self.record(
            feature=feature,
            agent=agent,
            mode=mode,
            decision=f"flag_{kind}",
            now=now,
            track_latency=False,
        )
        if sample_id is None:
            return
        with self._lock:
            if not self.available:
                return
            try:
                self._conn.execute(
                    "UPDATE hook_samples SET flag = ? WHERE id = ?", (kind, sample_id)
                )
                self._conn.commit()
            except sqlite3.Error:
                logger.debug("Failed to flag hook sample", exc_info=True)

    def summary(self, days: int = 7, now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else now
        since = int(now) - days * 86400
        features: dict[str, dict[str, Any]] = {}
        with self._lock:
            rows = []
            if self.available:
                rows = self._conn.execute(
                    "SELECT feature, agent, mode, decision, SUM(events), "
                    "SUM(tokens_before), SUM(tokens_after), SUM(latency_ms), "
                    "MAX(latency_max_ms) FROM hook_events WHERE hour >= ? "
                    "GROUP BY feature, agent, mode, decision",
                    (since,),
                ).fetchall()
            latency = {k: sorted(v) for k, v in self._latency.items()}
        for name in ALL_FEATURES:
            features[name] = _empty_feature()
        dispatch_errors = 0
        for feature, agent, mode, decision, events, before, after, lat, lat_max in rows:
            if feature == "_dispatch":
                dispatch_errors += events
                continue
            f = features.setdefault(feature, _empty_feature())
            f["events"] += events
            f["decisions"][decision] = f["decisions"].get(decision, 0) + events
            f["by_mode"][mode] = f["by_mode"].get(mode, 0) + events
            f["by_agent"][agent] = f["by_agent"].get(agent, 0) + events
            m = f["_modes"].setdefault(
                mode, {"events": 0, "applied": 0, "tokens_before": 0, "tokens_after": 0}
            )
            if decision.startswith("flag_"):
                kind = decision[len("flag_") :]
                f["flags"][kind] = f["flags"].get(kind, 0) + events
            elif decision not in _META_DECISIONS:
                f["invocations"] += events
                m["events"] += events
            if decision == "compress" and mode == "on":
                f["_compress_on"] += events
            if decision in APPLIED:
                f["applied"] += events
                f["tokens_before"] += before
                f["tokens_after"] += after
                m["applied"] += events
                m["tokens_before"] += before
                m["tokens_after"] += after
            f["latency_ms_total"] += lat
            f["latency_ms_max"] = max(f["latency_ms_max"], lat_max)
        for name, f in features.items():
            _finish_feature(f, latency.get(name) or [])
        return {"days": days, "features": features, "dispatch_errors": dispatch_errors}

    def close(self) -> None:
        with self._lock:
            if self.available:
                self._conn.close()
                self.available = False


def _pct(samples: list[float], q: float) -> float | None:
    if not samples:
        return None
    idx = min(len(samples) - 1, max(0, round(q * (len(samples) - 1))))
    return samples[idx]


def _empty_feature() -> dict[str, Any]:
    return {
        "events": 0,
        "invocations": 0,
        "decisions": {},
        "by_mode": {},
        "by_agent": {},
        "applied": 0,
        "tokens_before": 0,
        "tokens_after": 0,
        "latency_ms_total": 0.0,
        "latency_ms_max": 0.0,
        "flags": {},
        "_modes": {},
        "_compress_on": 0,
    }


def _rate(num: float, den: float) -> float | None:
    return num / den if den else None


def _finish_feature(f: dict[str, Any], samples: list[float]) -> None:
    decisions = f["decisions"]
    modes = f.pop("_modes")
    f["tokens_saved"] = f["tokens_before"] - f["tokens_after"]
    f["saved_ratio"] = _rate(f["tokens_saved"], f["tokens_before"])
    f["latency_ms_avg"] = f["latency_ms_total"] / f["events"] if f["events"] else 0
    f["latency_ms_p50"] = _pct(samples, 0.5)
    f["latency_ms_p95"] = _pct(samples, 0.95)
    del f["latency_ms_total"]
    f["asks"] = decisions.get("ask", 0)
    f["overrides"] = decisions.get("override", 0)
    f["override_rate"] = _rate(f["overrides"], f["asks"])
    f["skip_auto"] = decisions.get("skip_auto", 0)
    f["errors"] = decisions.get("error", 0)
    f["error_rate"] = _rate(f["errors"], f["invocations"])
    # Full outputs only exist after an "on" compression, so that is the base.
    compress_on = f.pop("_compress_on")
    f["raw_open"] = decisions.get("raw_open", 0)
    f["raw_open_rate"] = _rate(f["raw_open"], compress_on)
    f["tokens_saved_by_mode"] = {
        mode: m["tokens_before"] - m["tokens_after"] for mode, m in modes.items()
    }
    f["holdout"] = None
    if "holdout" in modes:
        f["holdout"] = {mode: _mode_view(modes.get(mode)) for mode in ("on", "holdout")}


def _mode_view(m: dict[str, Any] | None) -> dict[str, Any]:
    m = m or {"events": 0, "applied": 0, "tokens_before": 0, "tokens_after": 0}
    saved = m["tokens_before"] - m["tokens_after"]
    return {
        "events": m["events"],
        "applied": m["applied"],
        "applied_per_event": _rate(m["applied"], m["events"]),
        "tokens_saved": saved,
        "tokens_saved_per_event": _rate(saved, m["events"]),
    }


# ---------------------------------------------------------------------------
# Shadow -> on eligibility (proposal 6.2)
# ---------------------------------------------------------------------------


def _pct_str(value: float) -> str:
    return f"{value:.1%}"


def eligibility(name: str, f: dict[str, Any], mode: str) -> dict[str, str]:
    """Whether a feature has earned "on", per the proposal's 6.2 thresholds.

    status: "active" (already on and healthy), "eligible" (thresholds met),
    "needs_data" (not enough applications or verdicts yet) or "tune"
    (enough data, but a threshold or guard metric fails).
    """
    flags = f.get("flags") or {}
    applied = f.get("applied", 0)
    problems: list[str] = []

    # Every feature: hook latency and error budget.
    p95 = f.get("latency_ms_p95")
    max_p95 = LLM_MAX_P95_MS if name in LLM_FEATURES else RULES_MAX_P95_MS
    if p95 is not None and p95 >= max_p95:
        problems.append(f"p95 latency {p95:.0f} ms >= {max_p95:.0f} ms")
    error_rate = f.get("error_rate")
    if error_rate is not None and error_rate >= MAX_ERROR_RATE:
        problems.append(f"error rate {_pct_str(error_rate)} >= 0.5%")

    needs: str | None = None
    ok = ""
    if name in CACHE_FEATURES:
        ok = "cache guards are on by default"
    elif name in TOKEN_FEATURES:
        ratio = f.get("saved_ratio")
        wrong = flags.get("wrong_block", 0)
        rerun = max(f.get("raw_open_rate") or 0.0, _rate(wrong, applied) or 0.0)
        if applied < TOKENS_MIN_APPLIED:
            needs = f"{applied}/{TOKENS_MIN_APPLIED} applications"
        else:
            if ratio is None or ratio < TOKENS_MIN_SAVED_RATIO:
                problems.append(f"saves {_pct_str(ratio or 0)} of tokens (< 30%)")
            if rerun >= TOKENS_MAX_RERUN_RATE:
                problems.append(f"rerun/raw-open rate {_pct_str(rerun)} >= 5%")
            ok = f"saves {_pct_str(ratio or 0)}, rerun/raw-open {_pct_str(rerun)}"
    elif name in SAFETY_FEATURES:
        wrong = flags.get("wrong_block", 0)
        fp = max(
            f.get("override_rate") or 0.0,
            _rate(f.get("overrides", 0) + wrong, applied) or 0.0,
        )
        # Judge false positives once there is enough data, or while it is on.
        enough = applied >= SAFETY_MIN_APPLIED or (mode == "on" and applied)
        if fp >= SAFETY_MAX_FP_RATE and enough:
            problems.append(f"false-positive rate {_pct_str(fp)} >= 2%")
        if applied < SAFETY_MIN_APPLIED:
            needs = f"{applied}/{SAFETY_MIN_APPLIED} applications"
        ok = f"{applied} applications, false positives {_pct_str(fp)}"
    elif name in LLM_FEATURES:
        flagged = sum(flags.get(k, 0) for k in FLAG_KINDS)
        helpful = _rate(flags.get("helpful", 0), flagged)
        if flagged < LLM_MIN_FLAGGED:
            needs = f"{flagged}/{LLM_MIN_FLAGGED} user verdicts"
        elif helpful is not None and helpful < LLM_MIN_HELPFUL_RATE:
            problems.append(f"helpful in {_pct_str(helpful)} of verdicts (< 70%)")
        ok = f"helpful in {_pct_str(helpful or 0)} of {flagged} verdicts"
    else:
        return {"status": "needs_data", "reason": "no thresholds for this feature"}

    if problems:
        return {"status": "tune", "reason": "; ".join(problems)}
    if mode == "on":
        return {"status": "active", "reason": ok or "on"}
    if needs:
        hint = " (run it in shadow)" if mode == "off" else ""
        return {"status": "needs_data", "reason": needs + hint}
    return {"status": "eligible", "reason": ok}


# ---------------------------------------------------------------------------
# Benefit accounting (proposal 6.3)
# ---------------------------------------------------------------------------


def benefit_assumptions(**overrides: Any) -> dict[str, float]:
    out = dict(BENEFIT_DEFAULTS)
    for key, value in overrides.items():
        if key in out and value is not None:
            out[key] = value
    return out


def benefit(tokens_saved: int, assumptions: dict[str, float]) -> dict[str, Any]:
    """Turn tool-output tokens saved into context, USD and prefill time.

    A tool result is sent again on every later turn, mostly at the cache-read
    price after one cache write, so USD ~= saved x (write + R x read) / 1M.
    Locally there is no USD; Wardex's prefix cache reuses the prefix, so the
    gain is one prefill of the saved tokens: saved / prefill speed.
    """
    saved = max(0, int(tokens_saved))
    turns = assumptions["turns_remaining"]
    speed = assumptions["prefill_tok_per_s"]
    usd = (
        saved
        * (
            assumptions["cache_write_usd_per_mtok"]
            + turns * assumptions["cache_read_usd_per_mtok"]
        )
        / 1_000_000
    )
    return {
        "tokens_saved": saved,
        "context_tokens_saved": saved,
        "resent_tokens_avoided": int(saved * turns),
        "usd_saved": round(usd, 6),
        "prefill_seconds_saved": round(saved / speed, 3) if speed > 0 else None,
    }
