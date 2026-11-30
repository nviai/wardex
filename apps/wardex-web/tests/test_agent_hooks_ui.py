# SPDX-License-Identifier: Apache-2.0
"""Agent Hooks dashboard tab (templates/dashboard/_agent_hooks.html,
static/js/agent_hooks.js) and the admin API it uses."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from wardex_web import routes as webui

from wardex.admin.auth import require_admin
from wardex.agent_hooks import AgentHooksService
from wardex.agent_hooks.config import (
    FEATURE_ACTIONS,
    FEATURE_DEFAULTS,
    load_hooks_settings,
)
from wardex.api import hooks_routes

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "wardex_web"
HOOKS_JS = WEB / "static/js/agent_hooks.js"
TEMPLATE = WEB / "templates/dashboard/_agent_hooks.html"
I18N_DIR = WEB / "i18n"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    service = AgentHooksService(tmp_path / "base")
    monkeypatch.setattr(
        webui,
        "_host",
        webui.WebUIHost(
            version="test",
            require_admin=require_admin,
            is_admin=lambda request: True,
            ui_language=lambda: "en",
            main_api_key=lambda: None,
        ),
    )
    monkeypatch.setitem(webui.templates.env.globals, "version", "test")
    app = FastAPI()
    app.include_router(webui.router)
    app.include_router(hooks_routes.admin_router)
    app.dependency_overrides[webui.require_admin] = lambda: True
    hooks_routes.set_service_getter(lambda: service)
    try:
        with TestClient(app) as c:
            yield c, tmp_path / "base"
    finally:
        hooks_routes.set_service_getter(None)
        service.close()


# ------------------------------------------------------------------ markup


def test_dashboard_renders_agent_hooks_tab(client):
    c, _ = client
    html = c.get("/admin/dashboard").text
    # Desktop tab wired to its panel, plus the mobile menu entry.
    assert 'id="tab-hooks"' in html
    assert 'aria-controls="panel-hooks"' in html
    assert 'id="panel-hooks"' in html and 'aria-labelledby="tab-hooks"' in html
    assert html.count("setMainTab('hooks')") == 2
    assert 'x-data="agentHooks()"' in html
    # The component script loads before dashboard.js starts Alpine.
    assert html.index("js/agent_hooks.js") < html.index("js/dashboard.js")
    for text in (
        "Enable agent hooks",
        "If Wardex is unreachable",
        "Record effect",
        "Claude Code",
        "Ready for On",
        "Turns left in a session",
        "Override feature modes for a folder",
    ):
        assert text in html or text in HOOKS_JS.read_text(encoding="utf-8"), text


def test_main_tab_is_routable():
    js = (WEB / "static/js/dashboard.js").read_text(encoding="utf-8")
    tabs = re.search(r"DASHBOARD_MAIN_TABS = new Set\(\[([^\]]*)\]\)", js).group(1)
    assert "'hooks'" in tabs


def test_controls_are_labelled():
    html = TEMPLATE.read_text(encoding="utf-8")
    # Every switch has an accessible name.
    for match in re.finditer(r'role="switch"(.*?)>', html, re.S):
        attrs = match.group(1)
        assert "aria-labelledby" in attrs or "aria-label" in attrs, attrs
    for label_id in re.findall(r"labelledby='([a-z-]+)'", html):
        assert f'id="{label_id}"' in html, label_id
    # Selects and inputs have a label or an aria-label.
    for tag in re.finditer(r"<(select|input)\b([^>]*)>", html, re.S):
        attrs = tag.group(2)
        ident = re.search(r'\bid="([^"]+)"', attrs)
        labelled = "aria-label" in attrs or (
            ident and f'for="{ident.group(1)}"' in html
        )
        assert labelled, tag.group(0)


# ------------------------------------------------------------- JS contract


def _js_list(name: str) -> str:
    js = HOOKS_JS.read_text(encoding="utf-8")
    match = re.search(rf"var {name} = \[(.*?)\n    \];", js, re.S)
    assert match, name
    return match.group(1)


def test_feature_catalog_matches_server_features():
    ids = re.findall(r"\{ id: '([a-z_]+)', code:", _js_list("FEATURES"))
    assert sorted(ids) == sorted(FEATURE_DEFAULTS)


def test_tuning_knobs_exist_on_the_server():
    block = _js_list("TUNING")
    with_action = set()
    for row in re.finditer(
        r"feature: '([a-z_]+)', fields: \[(.*?)\]\s*(,\s*action: true)?", block
    ):
        feature, fields, action = row.groups()
        defaults = FEATURE_DEFAULTS[feature]
        for key in re.findall(r"key: '([a-z_]+)'", fields):
            assert isinstance(defaults[key], (int, float)), (feature, key)
        if action:
            with_action.add(feature)
    # Each feature with an action choice gets exactly one action control.
    assert with_action == set(FEATURE_ACTIONS)
    js = HOOKS_JS.read_text(encoding="utf-8")
    for values in FEATURE_ACTIONS.values():
        for value in values:
            assert re.search(rf"\b{value}: 'agent_hooks\.tune\.", js), value


def test_js_calls_only_admin_routes():
    js = HOOKS_JS.read_text(encoding="utf-8")
    assert "var API = '/admin/api/agent-hooks';" in js
    paths = {route.path for route in hooks_routes.admin_router.routes}
    used = {"/admin/api/agent-hooks" + p for p in ("", "/stats", "/samples", "/flag")}
    used |= {
        "/admin/api/agent-hooks/install/{agent}",
        "/admin/api/agent-hooks/uninstall/{agent}",
    }
    assert used <= paths
    for fragment in (
        "'/stats?'",
        "'/samples?'",
        "'/flag'",
        "'/install/'",
        "'/uninstall/'",
    ):
        assert fragment in js, fragment


# ------------------------------------------------------------------- i18n


def _referenced_keys() -> set[str]:
    source = TEMPLATE.read_text(encoding="utf-8") + HOOKS_JS.read_text(encoding="utf-8")
    keys = {
        k
        for k in re.findall(r"'(agent_hooks\.[a-z0-9_.]+)'", source)
        if not k.endswith(".")
    }
    js = HOOKS_JS.read_text(encoding="utf-8")
    for feature in FEATURE_DEFAULTS:
        keys |= {
            f"agent_hooks.feature.{feature}.title",
            f"agent_hooks.feature.{feature}.detail",
        }
    for row in re.findall(r"\{ id: '([a-z_]+)', feature:", js):
        keys |= {f"agent_hooks.tune.{row}", f"agent_hooks.tune.{row}.sub"}
    for unit in re.findall(r"key: '[a-z_]+', unit: '([A-Za-z]+)'", js):
        keys.add(f"agent_hooks.unit.{unit.lower()}")
    for group in ("tokens", "cache", "safety", "llm"):
        keys.add(f"agent_hooks.group.{group}")
    for name in ("off", "shadow", "on", "inherit"):
        keys.add(f"agent_hooks.mode.{name}")
    for status in ("eligible", "needs_data", "tune", "active"):
        keys.add(f"agent_hooks.eligibility.{status}")
    for kind in ("wrong_block", "wrong_allow", "helpful"):
        keys.add(f"agent_hooks.flag.{kind}")
    for state in ("trusted", "modified", "missing"):
        keys.add(f"agent_hooks.project_files.{state}")
    for tile in ("usd", "context", "resent", "prefill"):
        keys.add(f"agent_hooks.benefit.{tile}")
    keys.add("navbar.tab.hooks")
    return keys


def test_every_referenced_key_is_in_every_locale():
    en = json.loads((I18N_DIR / "en.json").read_text(encoding="utf-8"))
    keys = _referenced_keys()
    missing = sorted(k for k in keys if k not in en)
    assert not missing, missing
    locales = sorted(I18N_DIR.glob("*.json"))
    assert len(locales) == 12
    hook_keys = [k for k in en if k.startswith("agent_hooks.")] + ["navbar.tab.hooks"]
    for path in locales:
        locale = json.loads(path.read_text(encoding="utf-8"))
        # normalize_i18n.py keeps every locale in en.json's key order.
        assert list(locale) == list(en), path.name
        empty = [k for k in hook_keys if not locale.get(k)]
        assert not empty, (path.name, empty)
        # Placeholders survive translation.
        for key in hook_keys:
            assert set(re.findall(r"\{\w+\}", locale[key])) == set(
                re.findall(r"\{\w+\}", en[key])
            ), (path.name, key)


# ------------------------------------------------------- API round trips


def test_settings_round_trip_like_the_tab(client):
    c, base = client
    snap = c.get("/admin/api/agent-hooks").json()
    assert {"settings", "agents", "actions", "project_files", "settings_path"} <= set(
        snap
    )
    settings = snap["settings"]
    # What the tab sends: master switch, a mode, a knob, an action, a project.
    settings["enabled"] = True
    settings["fail_policy"] = "closed"
    settings["agents"]["codex"] = False
    settings["holdout_percent"] = 10
    settings["features"]["read_guard"]["mode"] = "on"
    settings["features"]["read_guard"]["action"] = "add_limit"
    settings["features"]["output_compress"]["threshold_tokens"] = 6000
    settings["projects"] = [
        {"path": "/tmp/repo", "features": {"bash_risk": {"mode": "off"}}}
    ]
    saved = c.put("/admin/api/agent-hooks", json=settings).json()["settings"]
    assert saved["enabled"] is True and saved["fail_policy"] == "closed"
    assert saved["agents"] == {"claude_code": True, "codex": False}
    assert saved["holdout_percent"] == 10
    assert saved["features"]["read_guard"]["action"] == "add_limit"
    assert saved["features"]["output_compress"]["threshold_tokens"] == 6000
    assert saved["projects"][0]["features"] == {"bash_risk": {"mode": "off"}}
    disk = load_hooks_settings(base)
    assert disk.feature("bash_risk", cwd="/tmp/repo")["mode"] == "off"
    assert disk.feature("bash_risk")["mode"] == "on"


@pytest.mark.parametrize("days", [1, 7, 30])
def test_stats_for_each_range(client, days):
    c, _ = client
    query = (
        f"days={days}&turns_remaining=20&cache_write_usd_per_mtok=5"
        "&cache_read_usd_per_mtok=0.2&prefill_tok_per_s=3000"
    )
    stats = c.get(f"/admin/api/agent-hooks/stats?{query}").json()
    assert stats["days"] == days
    assert set(FEATURE_DEFAULTS) <= set(stats["features"])
    row = stats["features"]["read_guard"]
    for field in ("events", "applied", "tokens_saved", "latency_ms_p95", "eligibility"):
        assert field in row, field
    assert {"usd_saved", "potential", "assumptions"} <= set(stats["benefit"])


@pytest.mark.parametrize("days", [0, 401])
def test_stats_rejects_out_of_range_days(client, days):
    c, _ = client
    assert c.get(f"/admin/api/agent-hooks/stats?days={days}").status_code == 422


def test_samples_and_flag(client):
    c, _ = client
    assert c.get("/admin/api/agent-hooks/samples?limit=50").json()["samples"] == []
    r = c.post(
        "/admin/api/agent-hooks/flag",
        json={"feature": "bash_risk", "kind": "wrong_block", "agent": "codex"},
    )
    assert r.status_code == 200 and r.json()["agent"] == "codex"
    flags = c.get("/admin/api/agent-hooks/stats?days=1").json()["features"][
        "bash_risk"
    ]["flags"]
    assert flags == {"wrong_block": 1}


def test_install_and_remove(client):
    c, _ = client
    snap = c.post("/admin/api/agent-hooks/install/claude").json()
    assert snap["agents"]["claude"]["installed"] is True
    snap = c.post("/admin/api/agent-hooks/uninstall/claude").json()
    assert snap["agents"]["claude"]["installed"] is False


# -------------------------------------------------------- JS behaviour


def _run(script: str):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the agent hooks UI tests")
    prelude = f"const H = require({json.dumps(str(HOOKS_JS))});\n"
    result = subprocess.run(
        [node, "-e", prelude + script], capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


def test_effect_cells():
    out = _run(r"""
const t = (key) => ({
    'agent_hooks.effect.warnings': '{count} shown',
    'agent_hooks.effect.see_bench': 'see bench',
    'agent_hooks.effect.flags': '{count} flagged',
    'agent_hooks.guard.raw_open': '{count} full-output reads',
    'agent_hooks.guard.denied': '{count} reads stopped',
    'agent_hooks.guard.skip_auto': '{count} skipped',
    'agent_hooks.effect.holdout': 'On {on} vs holdout {holdout} per call',
    'agent_hooks.effect.acted_share': '{percent} acted',
}[key] || key);
const F = (id) => H.featureInfo(id);
console.log(JSON.stringify({
    tokens: H.savedText(F('output_compress'), {tokens_saved: 12000, saved_ratio: 0.8, applied: 3}, t, 'en'),
    bench: H.savedText(F('cmd_rewrite'), {tokens_saved: 0, applied: 2}, t, 'en'),
    warn: H.savedText(F('model_switch_guard'), {decisions: {ask: 2, warn: 1}}, t, 'en'),
    none: H.savedText(F('bash_risk'), {decisions: {}}, t, 'en'),
    missing: H.savedText(F('bash_risk'), null, t, 'en'),
    raw: H.guardText(F('output_compress'), {raw_open: 4, decisions: {}}, t, 'en'),
    denied: H.guardText(F('read_guard'), {decisions: {deny: 7}}, t, 'en'),
    safety: H.guardText(F('bash_risk'), {decisions: {allow: 90, ask: 3, deny: 5, flag_helpful: 9}}, t, 'en'),
    overrides: H.overridesText({override_rate: 0.25, flags: {wrong_block: 2, helpful: 1}}, t, 'en'),
    noOverrides: H.overridesText({overrides: 0, flags: {}}, t, 'en'),
    holdout: H.holdoutText({on: {tokens_saved_per_event: 120.4}, holdout: {applied_per_event: 0.5}}, t),
    noHoldout: H.holdoutText(null, t),
    tone: H.eligibilityTone('unknown'),
    totals: H.totals({features: {output_compress: {events: 3, tokens_saved: 50}, bash_risk: {events: 4, tokens_saved: 9}}}),
    usd: H.formatUsd(1.234), dur: [H.formatDuration(30), H.formatDuration(90), H.formatDuration(7200)],
}));
""")
    assert out["tokens"] == "12,000 (80%)"
    assert out["bench"] == "see bench"
    assert out["warn"] == "3 shown"
    assert out["none"] == "–" and out["missing"] == "–"
    assert out["raw"] == "4 full-output reads"
    assert out["denied"] == "7 reads stopped"
    assert out["safety"] == "deny 5 · ask 3"
    assert out["overrides"] == "25% · 3 flagged"
    assert out["noOverrides"] == "–"
    assert out["holdout"] == "On 120 tok vs holdout 50% acted per call"
    assert out["noHoldout"] is None
    assert "neutral" in out["tone"]
    assert out["totals"] == {"calls": 7, "saved": 50}
    assert out["usd"] == "$1.23"
    assert out["dur"] == ["30.0 s", "1.5 min", "2.0 h"]


def test_settings_helpers():
    out = _run(r"""
const settings = {
    features: {cmd_rewrite: {mode: 'shadow'}, read_guard: {mode: 'off', max_read_tokens: 1}, rule_check: {mode: 'off'}},
    llm: {enabled: false}, projects: [],
};
H.setAllModes(settings, 'on');
const allOn = JSON.parse(JSON.stringify(settings.features));
H.addProject(settings, ' /repo/ ');
H.addProject(settings, '/repo');
H.setProjectMode(settings, '/repo', 'bash_risk', 'on');
const mode = H.projectMode(settings, '/repo', 'bash_risk');
const projects = JSON.parse(JSON.stringify(settings.projects));
H.setProjectMode(settings, '/repo', 'bash_risk', 'inherit');
console.log(JSON.stringify({
    allOn,
    known: H.knownFeatures(settings).map(f => f.id),
    projects,
    mode,
    inherit: H.projectMode(settings, '/repo', 'bash_risk'),
    afterRemove: H.removeProject(settings, '/repo').projects,
    same: H.sameSettings({a: 1, b: {c: 2}}, {b: {c: 2}, a: 1}),
    differ: H.sameSettings({a: 1}, {a: 2}),
    query: H.statsQuery(30, {turns_remaining: -5, cache_write_usd_per_mtok: 5, cache_read_usd_per_mtok: 0.2, prefill_tok_per_s: 0}),
    badRange: H.statsQuery(3, H.defaultAssumptions()),
    knob: [H.clampKnob('-3'), H.clampKnob('12'), H.clampKnob('x')],
}));
""")
    # The local-model feature stays off while that tier is off.
    assert out["allOn"]["cmd_rewrite"]["mode"] == "on"
    assert out["allOn"]["read_guard"] == {"mode": "on", "max_read_tokens": 1}
    assert out["allOn"]["rule_check"]["mode"] == "off"
    assert out["known"] == ["cmd_rewrite", "read_guard", "rule_check"]
    assert out["projects"] == [
        {"path": "/repo", "features": {"bash_risk": {"mode": "on"}}}
    ]
    assert out["mode"] == "on" and out["inherit"] == "inherit"
    assert out["afterRemove"] == []
    assert out["same"] is True and out["differ"] is False
    assert out["query"] == (
        "days=30&turns_remaining=0&cache_write_usd_per_mtok=5"
        "&cache_read_usd_per_mtok=0.2&prefill_tok_per_s=1"
    )
    assert out["badRange"].startswith("days=7&")
    assert out["knob"] == [0, 12, 0]


def test_switch_saves_keep_unsaved_knob_edits():
    out = _run(r"""
const calls = [];
const snapshot = (settings) => ({settings, agents: {}, actions: {}, project_files: [], settings_path: '/b/agent_hooks.json'});
let server = {enabled: false, features: {output_compress: {mode: 'shadow', threshold_tokens: 4000}}, llm: {enabled: false}, projects: []};
globalThis.document = {hidden: false, documentElement: {lang: 'en'}};
globalThis.t = (k) => k;
globalThis.fetch = async (url, options = {}) => {
    calls.push([options.method || 'GET', url, options.body ? JSON.parse(options.body) : null]);
    if ((options.method || 'GET') === 'PUT') server = JSON.parse(options.body);
    const body = url.includes('/stats') ? {features: {}, benefit: null} : snapshot(JSON.parse(JSON.stringify(server)));
    return {ok: true, status: 200, json: async () => body};
};
(async () => {
    const c = H.agentHooks();
    c.mainTab = 'hooks';
    await c.load();
    c.setKnob('output_compress', 'threshold_tokens', '6000');
    const pendingBefore = c.hasPendingChanges();
    await c.setEnabled(true);
    const afterSwitch = {
        sentThreshold: calls.filter(x => x[0] === 'PUT')[0][2].features.output_compress.threshold_tokens,
        draftThreshold: c.draft.features.output_compress.threshold_tokens,
        draftEnabled: c.draft.enabled,
        pending: c.hasPendingChanges(),
    };
    await c.save();
    console.log(JSON.stringify({
        pendingBefore, afterSwitch,
        saved: server.features.output_compress.threshold_tokens,
        enabled: server.enabled,
        pendingAfterSave: c.hasPendingChanges(),
        footer: c.footer(),
    }));
})().catch((e) => { console.error(e); process.exit(1); });
""")
    assert out["pendingBefore"] is True
    # The switch saves the last saved settings plus the switch only.
    assert out["afterSwitch"] == {
        "sentThreshold": 4000,
        "draftThreshold": 6000,
        "draftEnabled": True,
        "pending": True,
    }
    assert out["saved"] == 6000 and out["enabled"] is True
    assert out["pendingAfterSave"] is False
    assert out["footer"] == "agent_hooks.notice.saved"
