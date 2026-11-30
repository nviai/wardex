# SPDX-License-Identifier: Apache-2.0
"""Agent hooks measurement & control: samples, flags, guard metrics,
eligibility, benefit accounting, trusted project files and CLI set."""

import json
import logging
import os
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from wardex.agent_hooks import AgentHooksService, AgentHooksSettings
from wardex.agent_hooks import cli as hooks_cli
from wardex.agent_hooks import config as hooks_config
from wardex.agent_hooks import metrics as hm
from wardex.agent_hooks.config import load_hooks_settings, save_hooks_settings
from wardex.agent_hooks.metrics import HookMetrics
from wardex.api import hooks_routes


def _bash_pre(command, **extra):
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "session_id": "s1",
        **extra,
    }


def _write(base, data):
    base.mkdir(parents=True, exist_ok=True)
    (base / "agent_hooks.json").write_text(json.dumps(data))


@pytest.fixture(autouse=True)
def _clean_project_cache():
    hooks_config.clear_project_file_cache()
    yield
    hooks_config.clear_project_file_cache()


@pytest.fixture
def base(tmp_path):
    return tmp_path / "base"


def _rec(m, feature, decision, n=1, mode="shadow", before=0, after=0, **kw):
    for _ in range(n):
        m.record(feature=feature, agent="claude_code", mode=mode, decision=decision,
                 tokens_before=before, tokens_after=after, **kw)  # fmt: skip


# ------------------------------------------------------------------ samples


def test_samples_off_by_default_nothing_stored(base):
    _write(base, {"enabled": True, "features": {"cmd_rewrite": {"mode": "on"}}})
    svc = AgentHooksService(base)
    try:
        svc.handle("claude_code", "PreToolUse", _bash_pre("git status"))
        assert svc.samples()["samples"] == []
        assert svc.samples()["store_samples"] is False
    finally:
        svc.close()


def test_samples_stored_when_on(base):
    _write(
        base,
        {
            "enabled": True,
            "store_samples": True,
            "features": {"cmd_rewrite": {"mode": "on"}},
        },
    )
    svc = AgentHooksService(base)
    try:
        svc.handle("claude_code", "PreToolUse", _bash_pre("git status"))
        rows = svc.samples("cmd_rewrite")["samples"]
        assert len(rows) == 1
        row = rows[0]
        assert row["feature"] == "cmd_rewrite" and row["decision"] == "rewrite"
        assert row["mode"] == "on" and row["agent"] == "claude_code"
        assert row["sample"]["command"] == "git status"
        assert row["ts"] > 0 and row["flag"] is None
        assert svc.samples("read_guard")["samples"] == []
    finally:
        svc.close()


def test_samples_capped_per_feature_and_pruned(tmp_path, monkeypatch):
    monkeypatch.setattr(hm, "SAMPLES_PER_FEATURE", 5)
    m = HookMetrics(tmp_path / "h.sqlite3", retention_days=1)
    for i in range(8):
        m.add_sample(feature="a", agent="codex", mode="shadow", decision="x",
                     sample={"i": i})  # fmt: skip
    m.add_sample(feature="b", agent="codex", mode="shadow", decision="x",
                 sample={"i": 0}, now=time.time() - 3 * 86400)  # fmt: skip
    rows = m.samples("a", limit=100)
    assert [r["sample"]["i"] for r in rows] == [7, 6, 5, 4, 3]
    assert len(m.samples("b")) == 1
    m.close()
    # Reopening prunes rows past retention.
    m = HookMetrics(tmp_path / "h.sqlite3", retention_days=1)
    assert m.samples("b") == []
    assert len(m.samples()) == 5
    m.close()


# ------------------------------------------------------------------ flags


def test_flag_records_decision_and_marks_sample(base):
    _write(base, {"enabled": True, "store_samples": True,
                  "features": {"bash_risk": {"mode": "shadow"}}})  # fmt: skip
    svc = AgentHooksService(base)
    try:
        out = svc.flag("bash_risk", "wrong_block", "claude")
        assert out["decision"] == "flag_wrong_block" and out["mode"] == "shadow"
        assert out["agent"] == "claude_code"
        svc.metrics().add_sample(
            feature="read_guard", agent="codex", mode="on", decision="deny",
            sample={"path": "x"},
        )  # fmt: skip
        sid = svc.samples()["samples"][0]["id"]
        out = svc.flag(None, "helpful", sample_id=sid)
        assert out["feature"] == "read_guard" and out["agent"] == "codex"
        assert out["mode"] == "on"
        assert svc.samples()["samples"][0]["flag"] == "helpful"
        stats = svc.stats()
        assert stats["features"]["bash_risk"]["flags"] == {"wrong_block": 1}
        assert stats["features"]["read_guard"]["flags"] == {"helpful": 1}
        # Flags are verdicts, not hook calls.
        assert stats["features"]["bash_risk"]["invocations"] == 0
        for bad in (("nope", "helpful"), ("bash_risk", "meh")):
            with pytest.raises(ValueError):
                svc.flag(*bad)
        with pytest.raises(ValueError):
            svc.flag("bash_risk", "helpful", "cursor")
        with pytest.raises(ValueError):
            svc.flag(None, "helpful", sample_id=9999)
    finally:
        svc.close()


# ------------------------------------------------------------ guard metrics


def test_summary_guard_metrics(tmp_path):
    m = HookMetrics(tmp_path / "h.sqlite3")
    _rec(m, "bash_risk", "ask", 10, mode="on")
    _rec(m, "bash_risk", "override", 3, mode="on")
    _rec(m, "bash_risk", "pass", 5, mode="on")
    _rec(m, "output_compress", "compress", 4, mode="on", before=1000, after=100)
    _rec(m, "output_compress", "compress", 6, mode="shadow", before=1000, after=100)
    _rec(m, "output_compress", "raw_open", 1, mode="on")
    _rec(m, "cmd_rewrite", "skip_auto", 2)
    _rec(m, "cmd_rewrite", "rewrite", 2, mode="on")
    _rec(m, "cmd_rewrite", "rewrite", 1, mode="holdout")
    _rec(m, "cmd_rewrite", "pass", 1, mode="holdout")
    m.record(feature="_dispatch", agent="codex", mode="-", decision="error")
    s = m.summary()
    f = s["features"]
    assert s["dispatch_errors"] == 1 and "_dispatch" not in f
    assert f["bash_risk"]["asks"] == 10 and f["bash_risk"]["overrides"] == 3
    assert f["bash_risk"]["override_rate"] == pytest.approx(0.3)
    assert f["bash_risk"]["invocations"] == 15
    oc = f["output_compress"]
    assert oc["raw_open_rate"] == pytest.approx(0.25)  # 1 of 4 "on" compressions
    assert oc["tokens_saved_by_mode"] == {"on": 3600, "shadow": 5400}
    assert oc["holdout"] is None
    cr = f["cmd_rewrite"]
    assert cr["skip_auto"] == 2
    assert cr["holdout"]["on"]["applied_per_event"] == pytest.approx(1.0)
    assert cr["holdout"]["holdout"]["events"] == 2
    assert cr["holdout"]["holdout"]["applied_per_event"] == pytest.approx(0.5)
    # Every known feature is present, even without data.
    assert set(hm.ALL_FEATURES) <= set(f)
    assert f["secret_scan"]["override_rate"] is None
    m.close()


# --------------------------------------------------------------- eligibility


@pytest.mark.parametrize(
    ("name", "f", "mode", "status"),
    [
        # tokens group
        ("output_compress", {"applied": 5, "tokens_before": 100}, "shadow",
         "needs_data"),
        ("output_compress", {"applied": 50, "saved_ratio": 0.6}, "shadow",
         "eligible"),
        ("output_compress", {"applied": 50, "saved_ratio": 0.1}, "shadow", "tune"),
        ("output_compress", {"applied": 50, "saved_ratio": 0.6,
                             "raw_open_rate": 0.2}, "on", "tune"),
        ("cmd_rewrite", {"applied": 50, "saved_ratio": 0.6,
                         "flags": {"wrong_block": 5}}, "shadow", "tune"),
        ("read_guard", {"applied": 50, "saved_ratio": 0.9}, "on", "active"),
        # safety group
        ("bash_risk", {"applied": 50}, "shadow", "needs_data"),
        ("bash_risk", {"applied": 250, "flags": {"wrong_block": 1}}, "shadow",
         "eligible"),
        ("bash_risk", {"applied": 250, "flags": {"wrong_block": 10}}, "shadow",
         "tune"),
        ("secret_scan", {"applied": 300, "override_rate": 0.05}, "on", "tune"),
        ("secret_scan", {"applied": 300, "override_rate": 0.0}, "on", "active"),
        # LLM group
        ("rule_check", {"flags": {"helpful": 2}}, "shadow", "needs_data"),
        ("rule_check", {"flags": {"helpful": 8, "wrong_allow": 2}}, "shadow",
         "eligible"),
        ("diff_review", {"flags": {"helpful": 5, "wrong_block": 5}}, "shadow",
         "tune"),
        ("diff_review", {"flags": {"helpful": 10}, "latency_ms_p95": 4000.0},
         "shadow", "tune"),
        # cache group
        ("model_switch_guard", {}, "on", "active"),
        ("resume_cache_notice", {}, "shadow", "eligible"),
        # every feature: latency and errors
        ("resume_cache_notice", {"latency_ms_p95": 80.0}, "on", "tune"),
        ("bash_risk", {"applied": 250, "error_rate": 0.01}, "shadow", "tune"),
        ("bash_risk", {}, "off", "needs_data"),
    ],
)  # fmt: skip
def test_eligibility(name, f, mode, status):
    full = {"applied": 0, "flags": {}, "latency_ms_p95": None, "error_rate": None,
            "override_rate": None, "overrides": 0, "raw_open_rate": None,
            "saved_ratio": None, **f}  # fmt: skip
    result = hm.eligibility(name, full, mode)
    assert result["status"] == status, result
    assert isinstance(result["reason"], str) and result["reason"]


# --------------------------------------------------------- benefit accounting


def test_benefit_formula():
    a = hm.benefit_assumptions(turns_remaining=10)
    b = hm.benefit(1_000_000, a)
    assert b["usd_saved"] == pytest.approx(5.0 + 10 * 0.20)
    assert b["prefill_seconds_saved"] == pytest.approx(1_000_000 / 3000, rel=1e-3)
    assert b["context_tokens_saved"] == 1_000_000
    assert b["resent_tokens_avoided"] == 10_000_000
    assert hm.benefit(-5, a)["tokens_saved"] == 0


def test_stats_benefit_and_eligibility(base):
    _write(base, {"enabled": True, "features": {"output_compress": {"mode": "on"}}})
    svc = AgentHooksService(base)
    try:
        m = svc.metrics()
        _rec(m, "output_compress", "compress", 2, mode="on", before=600_000,
             after=100_000)  # fmt: skip
        _rec(m, "read_guard", "deny", 1, mode="shadow", before=20_000)
        stats = svc.stats(turns_remaining=0, cache_write_usd_per_mtok=2.0,
                          prefill_tok_per_s=1000)  # fmt: skip
        total = stats["benefit"]
        assert total["tokens_saved"] == 1_000_000
        assert total["usd_saved"] == pytest.approx(2.0)
        assert total["prefill_seconds_saved"] == pytest.approx(1000)
        assert total["potential"]["tokens_saved"] == 20_000
        assert total["assumptions"] == {
            "turns_remaining": 0,
            "cache_write_usd_per_mtok": 2.0,
            "cache_read_usd_per_mtok": 0.20,
            "prefill_tok_per_s": 1000,
        }
        oc = stats["features"]["output_compress"]
        assert oc["benefit"]["tokens_saved"] == 1_000_000
        assert oc["eligibility"]["status"] == "active"
        assert stats["features"]["read_guard"]["benefit"]["tokens_saved"] == 0
        assert "benefit" not in stats["features"]["bash_risk"]
        for name in stats["modes"]:
            assert stats["features"][name]["eligibility"]["status"] in {
                "eligible", "needs_data", "tune", "active"
            }  # fmt: skip
    finally:
        svc.close()


# ------------------------------------------------------------------ routes


@pytest.fixture
def svc(base):
    _write(base, {"enabled": True, "store_samples": True,
                  "features": {"cmd_rewrite": {"mode": "on"}}})  # fmt: skip
    service = AgentHooksService(base)
    yield service
    service.close()


@pytest.mark.parametrize(
    ("router", "prefix"),
    [
        (hooks_routes.router, "/v1/hooks"),
        (hooks_routes.admin_router, "/admin/api/agent-hooks"),
    ],
)
def test_routes_samples_flag_stats(svc, router, prefix, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    app = FastAPI()
    app.include_router(hooks_routes.router)
    app.include_router(hooks_routes.event_router)
    if router is hooks_routes.admin_router:
        app.include_router(router)
    hooks_routes.set_service_getter(lambda: svc)
    try:
        with TestClient(app) as c:
            c.post("/v1/hooks/claude/pre-tool-use", json=_bash_pre("git status"))
            samples = c.get(f"{prefix}/samples?feature=cmd_rewrite&limit=5").json()
            assert samples["store_samples"] is True
            assert samples["samples"][0]["decision"] == "rewrite"
            r = c.post(f"{prefix}/flag", json={"feature": "cmd_rewrite",
                                                "agent": "claude",
                                                "kind": "wrong_block"})  # fmt: skip
            assert r.status_code == 200 and r.json()["decision"] == "flag_wrong_block"
            assert c.post(f"{prefix}/flag", json={"feature": "x",
                                                  "kind": "helpful"}).status_code == 422  # fmt: skip
            assert c.post(f"{prefix}/flag", json=[1]).status_code == 422
            stats = c.get(
                f"{prefix}/stats?turns_remaining=5&cache_read_usd_per_mtok=0.1"
            ).json()
            assert stats["benefit"]["assumptions"]["turns_remaining"] == 5
            assert stats["features"]["cmd_rewrite"]["flags"] == {"wrong_block": 1}
            assert "eligibility" in stats["features"]["cmd_rewrite"]
            assert "override_rate" in stats["features"]["bash_risk"]
            assert c.get(f"{prefix}/stats?prefill_tok_per_s=0").status_code == 422
    finally:
        hooks_routes.set_service_getter(None)


def test_admin_snapshot_lists_trusted_files(base, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    repo = tmp_path / "repo"
    (repo / ".wardex").mkdir(parents=True)
    toml = repo / ".wardex" / "hooks.toml"
    toml.write_text('[features.read_guard]\nmode = "off"\n')
    real = os.path.realpath(toml)
    _write(base, {"trusted_project_files": [
        {"path": real, "sha256": hooks_config.file_sha256(real)},
        {"path": str(tmp_path / "gone.toml"), "sha256": "0" * 64},
    ]})  # fmt: skip
    service = AgentHooksService(base)
    app = FastAPI()
    app.include_router(hooks_routes.admin_router)
    hooks_routes.set_service_getter(lambda: service)
    try:
        with TestClient(app) as c:
            snap = c.get("/admin/api/agent-hooks").json()
            assert len(snap["settings"]["trusted_project_files"]) == 2
            assert [p["state"] for p in snap["project_files"]] == [
                "trusted",
                "missing",
            ]
            toml.write_text('[features.read_guard]\nmode = "on"\n')
            snap = c.get("/admin/api/agent-hooks").json()
            assert snap["project_files"][0]["state"] == "modified"
    finally:
        hooks_routes.set_service_getter(None)
        service.close()


# ------------------------------------------------------ project hooks.toml


def _repo(tmp_path, body='[features.read_guard]\nmode = "off"\nmax_read_tokens = 5\n'):
    repo = tmp_path / "repo"
    (repo / ".wardex").mkdir(parents=True)
    (repo / "src" / "deep").mkdir(parents=True)
    (repo / ".wardex" / "hooks.toml").write_text(body)
    return repo


def test_project_file_ignored_until_trusted(tmp_path, caplog):
    repo = _repo(tmp_path)
    cwd = str(repo / "src" / "deep")
    settings = AgentHooksSettings.from_dict(
        {"features": {"read_guard": {"mode": "on"}}}
    )
    with caplog.at_level(logging.WARNING, logger="wardex.agent_hooks.config"):
        assert settings.feature("read_guard", cwd)["mode"] == "on"
        assert settings.feature("read_guard", cwd)["mode"] == "on"
    assert sum("untrusted" in r.message for r in caplog.records) == 1

    path = os.path.realpath(repo / ".wardex" / "hooks.toml")
    trusted = AgentHooksSettings.from_dict({
        "features": {"read_guard": {"mode": "on"}},
        "trusted_project_files": [
            {"path": path, "sha256": hooks_config.file_sha256(path)}
        ],
    })  # fmt: skip
    cfg = trusted.feature("read_guard", cwd)
    assert cfg["mode"] == "off" and cfg["max_read_tokens"] == 5
    # Outside the repo: untouched.
    assert trusted.feature("read_guard", str(tmp_path))["mode"] == "on"

    # A modified file is ignored again (mtime/size change invalidates cache).
    (repo / ".wardex" / "hooks.toml").write_text(
        '[features.read_guard]\nmode = "shadow"\n# edited\n'
    )
    assert trusted.feature("read_guard", cwd)["mode"] == "on"


def test_projects_entry_wins_over_project_file(tmp_path):
    repo = _repo(tmp_path)
    path = os.path.realpath(repo / ".wardex" / "hooks.toml")
    settings = AgentHooksSettings.from_dict({
        "trusted_project_files": [
            {"path": path, "sha256": hooks_config.file_sha256(path)}
        ],
        "projects": [{"path": str(repo), "features": {"read_guard": {"mode": "shadow"}}}],
    })  # fmt: skip
    cfg = settings.feature("read_guard", str(repo))
    assert cfg["mode"] == "shadow"  # agent_hooks.json projects entry
    assert cfg["max_read_tokens"] == 5  # knob from the trusted file survives


def test_project_file_bad_toml_and_unknown_features(tmp_path):
    repo = _repo(
        tmp_path,
        body='[features.nope]\nmode = "on"\n[features.cmd_rewrite]\nmode = "loud"\n',
    )
    path = os.path.realpath(repo / ".wardex" / "hooks.toml")
    settings = AgentHooksSettings.from_dict({
        "trusted_project_files": [
            {"path": path, "sha256": hooks_config.file_sha256(path)}
        ],
    })  # fmt: skip
    assert settings.feature("cmd_rewrite", str(repo))["mode"] == "shadow"
    (repo / ".wardex" / "hooks.toml").write_text("not [ toml")
    assert settings.feature("cmd_rewrite", str(repo))["mode"] == "shadow"


def test_project_file_lookup_is_cached(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    settings = AgentHooksSettings()
    settings.feature("read_guard", str(repo))
    calls = []
    real = hooks_config.find_project_file
    monkeypatch.setattr(
        hooks_config, "find_project_file", lambda p: calls.append(p) or real(p)
    )
    for _ in range(50):
        settings.feature("read_guard", str(repo))
    assert calls == []


# --------------------------------------------------------------------- CLI


@pytest.fixture
def cli_base(tmp_path, monkeypatch):
    monkeypatch.setenv("WARDEX_BASE_PATH", str(tmp_path))
    return tmp_path


def _set(target, value):
    return hooks_cli.hooks_command(
        SimpleNamespace(hooks_action="set", target=target, value=value)
    )


def test_cli_set_new_targets(cli_base):
    assert _set("llm", "on") == 0
    assert _set("llm-model", "qwen3-4b") == 0
    assert _set("store-samples", "on") == 0
    assert _set("holdout", "10") == 0
    assert _set("output_compress.threshold_tokens", "2500") == 0
    assert _set("read_guard.action", "add_limit") == 0
    assert _set("diff_review.mode", "shadow") == 0
    s = load_hooks_settings(cli_base)
    assert s.llm["enabled"] is True and s.llm["model"] == "qwen3-4b"
    assert s.store_samples is True and s.holdout_percent == 10
    assert s.feature("output_compress")["threshold_tokens"] == 2500
    assert s.feature("read_guard")["action"] == "add_limit"
    assert s.feature("diff_review")["mode"] == "shadow"
    for bad in (
        ("holdout", "60"),
        ("holdout", "x"),
        ("llm", "maybe"),
        ("store-samples", "1"),
        ("output_compress.nope", "1"),
        ("output_compress.threshold_tokens", "many"),
        ("read_guard.action", "explode"),
        ("nope.mode", "on"),
    ):
        assert _set(*bad) == 1, bad
    assert _set("llm-model", "none") == 0
    assert load_hooks_settings(cli_base).llm["model"] == ""


def test_cli_trust_untrust(cli_base, tmp_path, monkeypatch, capsys):
    repo = _repo(tmp_path)
    monkeypatch.chdir(repo / "src")
    run = hooks_cli.hooks_command
    assert run(SimpleNamespace(hooks_action="trust", path=None)) == 0
    s = load_hooks_settings(cli_base)
    path = os.path.realpath(repo / ".wardex" / "hooks.toml")
    assert s.trusted_project_files == [
        {"path": path, "sha256": hooks_config.file_sha256(path)}
    ]
    assert "read_guard" in capsys.readouterr().out
    assert s.feature("read_guard", str(repo / "src"))["mode"] == "off"
    # Trusting again replaces, not duplicates.
    assert run(SimpleNamespace(hooks_action="trust", path=str(repo))) == 0
    assert len(load_hooks_settings(cli_base).trusted_project_files) == 1
    assert run(SimpleNamespace(hooks_action="untrust", path=str(repo))) == 0
    assert load_hooks_settings(cli_base).trusted_project_files == []
    assert run(SimpleNamespace(hooks_action="untrust", path=str(repo))) == 1
    assert run(SimpleNamespace(hooks_action="trust", path=str(tmp_path / "x"))) == 1


def test_cli_samples_and_flag(cli_base, capsys):
    save_hooks_settings(cli_base, AgentHooksSettings.from_dict({"store_samples": True}))
    m = HookMetrics(cli_base / "hooks.sqlite3")
    m.add_sample(feature="bash_risk", agent="codex", mode="shadow", decision="ask",
                 sample={"rule": "rm_rf"})  # fmt: skip
    m.close()
    run = hooks_cli.hooks_command
    assert run(SimpleNamespace(hooks_action="samples", feature=None, limit=5,
                               json=False)) == 0  # fmt: skip
    assert "rm_rf" in capsys.readouterr().out
    assert run(SimpleNamespace(hooks_action="flag", feature="bash_risk",
                               kind="wrong_block", agent="codex",
                               sample=None)) == 0  # fmt: skip
    assert run(SimpleNamespace(hooks_action="flag", feature="nope", kind="helpful",
                               agent=None, sample=None)) == 1  # fmt: skip
    m = HookMetrics(cli_base / "hooks.sqlite3")
    assert m.summary()["features"]["bash_risk"]["flags"] == {"wrong_block": 1}
    m.close()


def test_format_stats_shows_benefit_and_eligibility(base):
    _write(base, {"enabled": True, "features": {"output_compress": {"mode": "on"}}})
    service = AgentHooksService(base)
    try:
        _rec(service.metrics(), "output_compress", "compress", 1, mode="on",
             before=10_000, after=1_000)  # fmt: skip
        text = hooks_cli.format_stats(service.stats())
    finally:
        service.close()
    assert "usd" in text and "prefill s" in text and "eligibility" in text
    assert "active" in text and "Saved (on): 9,000 tokens" in text


def test_stats_query_params():
    args = SimpleNamespace(days=3, turns=7, write_price=None, read_price=0.3,
                           prefill_speed=None)  # fmt: skip
    q = hooks_cli._stats_query(args)
    assert "days=3" in q and "turns_remaining=7" in q
    assert "cache_read_usd_per_mtok=0.3" in q and "write" not in q
