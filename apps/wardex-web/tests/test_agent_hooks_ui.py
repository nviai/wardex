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
        "Turn on agent hooks",
        "Install in your agents",
        "Local model for smart checks",
        "Protections",
        "If Wardex is unreachable",
        "Record effect",
        "Claude Code",
        "Ready for On",
        "Override feature modes for a folder",
        "Warn about prompt injection",
        "Injection check time limit",
        "Hide personal info",
        "Personal-info check time limit",
        "Also hide (custom prompt)",
        "Never hide",
        "Also mask what goes through the Wardex gateway",
        "Put real values back in file edits",
    ):
        assert text in html or text in HOOKS_JS.read_text(encoding="utf-8"), text
    # Token savings are gone for good.
    for text in ("Save tokens", "Turns left in a session", "Cloud cost saved"):
        assert text not in html, text


def test_sub_tabs_are_setup_activity_and_advanced():
    html = TEMPLATE.read_text(encoding="utf-8")
    # A tablist of Setup / Activity / Advanced (like the app), each tab tied
    # to the panel.
    assert 'role="tablist"' in html and 'role="tabpanel"' in html
    assert (
        "[('setup', 'list-checks'), ('activity', 'chart-column'),"
        " ('advanced', 'sliders-horizontal')]"
    ) in html
    assert ':aria-selected="hooksTab ===' in html
    assert ":id=\"'hooks-panel-' + hooksTab\"" in html
    # Neither the General / Guard layout nor anything about token savings.
    for gone in (
        "'general'",
        "'guard'",
        "'tokens'",
        "hooks-benefit-title",
        "hooks-overview-title",
        "agent_hooks.effect.saved",
        "agent_hooks.overview.",
        "agent_hooks.banner.",
        "agent_hooks.group.",
        "setupState()",
        "resetTabModes()",
    ):
        assert gone not in html, gone
    # Which card sits on which tab, in page order.
    cards = re.findall(
        r'<section x-show="hooksTab === \'([a-z]+)\'[^"]*"[^>]*aria-labelledby="hooks-([a-z-]+)-title"',
        html,
    )
    assert cards == [
        ("setup", "steps"),
        ("setup", "protections"),
        ("activity", "effect"),
        ("activity", "samples"),
        ("advanced", "modes"),
        ("advanced", "behaviour"),
        ("advanced", "llm"),
        ("advanced", "tuning"),
        ("advanced", "projects"),
    ]
    # Effect columns: Feature, Calls, Acted, Decisions, p95, Overrides, Status, flag.
    effect = html[html.index('aria-labelledby="hooks-effect-title"') :]
    head = effect[effect.index("<thead") : effect.index("</thead>")]
    assert re.findall(r"t\('agent_hooks\.(?:effect|flag)\.([a-z0-9_]+)'\)", head) == [
        "feature", "events", "applied", "decisions", "p95", "overrides", "status", "help",
    ]
    js = HOOKS_JS.read_text(encoding="utf-8")
    for gone in ("ASSUMPTIONS", "benefit", "tokens_saved", "turns_remaining"):
        assert gone not in js, gone


def test_get_started_has_three_steps_and_one_switch_per_protection():
    html = TEMPLATE.read_text(encoding="utf-8")
    steps = html[html.index('aria-labelledby="hooks-steps-title"') :]
    steps = steps[: steps.index("</section>")]
    assert re.findall(r'data-step="([a-z]+)"', steps) == ["enable", "install", "model"]
    # Each step shows its state: done, to do or needs attention, also as text.
    assert re.findall(r"\{\{ step_state\('([a-z]+)'\) \}\}", steps) == ["enable", "install", "model"]
    for state in ("done", "todo", "attention"):
        assert f"stepState('{{{{ step }}}}') === '{state}'" in html, state
    assert "stepStateLabel('{{ step }}')" in html
    enable, install, model = re.split(r'<li class="[^"]*" data-step="[a-z]+"', steps)[1:]
    # 1. The master switch; Paused and Resume show only while paused.
    assert "setEnabled(!enabled())" in enable and "enableSubtitle()" in enable
    assert enable.count("x-show=\"stepState('enable') === 'attention'\"") == 2
    assert "setPaused(false)" in enable
    # 2. One row per agent: path, state, Install / Reinstall / Remove, hint.
    for call in (
        "agentPath(agent)", "agentStateLabel(agent)", "agentActionLabel(agent)",
        "toggleInstall(agent)", "agentHint(agent)",
    ):
        assert call in install, call
    # 3. The local model: hidden on a server without that tier.
    assert model.lstrip().startswith("x-show=\"hasStep('model')\"")
    assert "setLLM(!llmEnabled())" in model and "llmModelStatus()" in model
    assert "setMainTab('models')" in model
    # Protections: a switch each, off while only measuring, S3/Q1 locked
    # without the local model.
    card = html[html.index('aria-labelledby="hooks-protections-title"') :]
    card = card[: card.index("</section>")]
    assert '<template x-for="info in features()" :key="info.id">' in card
    assert (
        "hook_switch('protectionOn(info)', 'setProtection(info, !protectionOn(info))',"
        " label=\"featureLabel(info)\", disabled='blocked(info)')"
    ) in card
    assert 'x-show="measuring(info)"' in card and "protectionNote(info)" in card
    # Reset to recommended asks the server, for every feature at once.
    assert 'id="hooks-reset-modes" @click="resetModes()"' in card
    # Advanced: the three modes per feature, and the kill switch.
    modes = html[html.index('aria-labelledby="hooks-modes-title"') :]
    modes = modes[: modes.index("</section>")]
    assert "setFeatureMode(info.id, '{value}')" in modes and ':disabled="blocked(info)"' in modes
    behaviour = html[html.index('aria-labelledby="hooks-behaviour-title"') :]
    behaviour = behaviour[: behaviour.index("</section>")]
    assert "hook_switch('paused()', 'setPaused(!paused())'" in behaviour
    assert 'x-show="hasPause()"' in behaviour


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


def test_feature_catalog_is_guard_only_in_display_order():
    rows = re.findall(
        r"\{ id: '([a-z_]+)', code: '([A-Z0-9]+)', group: '([a-z]+)'", _js_list("FEATURES")
    )
    assert rows == [
        ("bash_risk", "S1", "safety"),
        ("secret_scan", "S2", "safety"),
        # S6 works on pattern rules alone: not greyed with the local-model tier.
        ("injection_check", "S6", "safety"),
        # S7 too: pattern rules alone, the local model adds names and more.
        ("pii_mask", "S7", "safety"),
        ("generated_guard", "S4", "safety"),
        ("auto_dry_run", "S5", "safety"),
        ("rule_check", "S3", "llm"),
        ("diff_review", "Q1", "llm"),
    ]
    tuning = re.findall(r"\{ id: '([a-z_]+)', feature: '([a-z_]+)'", _js_list("TUNING"))
    assert tuning == [
        ("generated_action", "generated_guard"),
        ("injection_timeout", "injection_check"),
        ("pii_timeout", "pii_mask"),
        ("rule_timeout", "rule_check"),
        ("review_limits", "diff_review"),
    ]
    # S7's kinds are the server's, in its order.
    from wardex.agent_hooks.pii import ALL_KINDS, LLM_KINDS

    kinds = re.findall(r"\{ id: '([a-z_]+)', llm: (true|false) \}", _js_list("PII_KINDS"))
    assert [k for k, _ in kinds] == list(ALL_KINDS)
    assert [k for k, llm in kinds if llm == "true"] == list(LLM_KINDS)
    assert FEATURE_DEFAULTS["pii_mask"]["kinds"] == list(ALL_KINDS)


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
    used = {
        "/admin/api/agent-hooks" + p
        for p in ("", "/stats", "/samples", "/flag", "/pause", "/reset-modes")
    }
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
        "'/pause'",
        "'/reset-modes'",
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
    for state in ("done", "todo", "attention"):
        keys.add(f"agent_hooks.step.{state}")
    for status in ("unknown", "using", "saved_not_loaded", "none"):
        keys.add(f"agent_hooks.step.model.{status}")
    for agent in re.findall(r"install: '([a-z]+)'", js):
        keys.add(f"agent_hooks.agent.{agent}.hint")
    for name in ("off", "shadow", "on", "inherit"):
        keys.add(f"agent_hooks.mode.{name}")
    for status in ("eligible", "needs_data", "tune", "active"):
        keys.add(f"agent_hooks.eligibility.{status}")
    for kind in ("wrong_block", "wrong_allow", "helpful"):
        keys.add(f"agent_hooks.flag.{kind}")
    for state in ("trusted", "modified", "missing"):
        keys.add(f"agent_hooks.project_files.{state}")
    for kind in re.findall(r"\{ id: '([a-z_]+)', llm:", js):
        keys.add(f"agent_hooks.pii.kind.{kind}")
    keys.add("navbar.tab.hooks")
    return keys


def test_every_referenced_key_is_in_every_locale():
    en = json.loads((I18N_DIR / "en.json").read_text(encoding="utf-8"))
    keys = _referenced_keys()
    missing = sorted(k for k in keys if k not in en)
    assert not missing, missing
    locales = sorted(I18N_DIR.glob("*.json"))
    assert [path.stem for path in locales] == ["en", "vi"]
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


def test_token_feature_keys_are_gone():
    en = json.loads((I18N_DIR / "en.json").read_text(encoding="utf-8"))
    removed = (
        "cmd_rewrite", "output_compress", "test_summary", "read_guard",
        "mcp_trim", "model_switch_guard", "resume_cache_notice",
    )
    leftovers = [
        k
        for k in en
        if k.startswith(("agent_hooks.benefit.", "agent_hooks.section.benefit", "agent_hooks.overview."))
        or k in ("agent_hooks.tab.tokens", "agent_hooks.effect.saved", "agent_hooks.group.tokens")
        or any(k.startswith(f"agent_hooks.feature.{f}.") for f in removed)
    ]
    assert not leftovers, leftovers
    # S6 sits right after S2 and S7 right after S6; their knobs come before S3's.
    keys = list(en)
    assert keys.index("agent_hooks.feature.injection_check.title") == (
        keys.index("agent_hooks.feature.secret_scan.detail") + 1
    )
    assert keys.index("agent_hooks.feature.pii_mask.title") == (
        keys.index("agent_hooks.feature.injection_check.detail") + 1
    )
    assert keys.index("agent_hooks.tune.injection_timeout.sub") == (
        keys.index("agent_hooks.tune.pii_timeout") - 1
    )
    assert keys.index("agent_hooks.tune.pii_timeout.sub") == (
        keys.index("agent_hooks.tune.rule_timeout") - 1
    )
    # Step 3 says which checks use the local model.
    for check in ("prompt-injection", "personal-info", "rule", "bug"):
        assert check in en["agent_hooks.step.model.sub"], check
    # The General / Guard layout's strings went with it.
    old_layout = [
        k
        for k in en
        if k.startswith(("agent_hooks.banner.", "agent_hooks.group.", "agent_hooks.agent.switch."))
        or k in (
            "agent_hooks.tab.general", "agent_hooks.tab.guard", "agent_hooks.effect.guard",
            "agent_hooks.effect.total.guard", "agent_hooks.row.llm", "agent_hooks.row.llm.sub",
            "agent_hooks.row.enabled", "agent_hooks.pii.kinds.model.off",
        )
    ]
    assert not old_layout, old_layout
    # The free-text model field became a picker.
    assert "agent_hooks.row.llm_model.placeholder" not in en


# ------------------------------------------------------- API round trips


def test_settings_round_trip_like_the_tab(client):
    c, base = client
    snap = c.get("/admin/api/agent-hooks").json()
    assert {
        "settings", "agents", "actions", "project_files", "settings_path", "llm_models",
    } <= set(snap)
    # The model picker's choices: a list (empty with no model loaded).
    assert isinstance(snap["llm_models"], list)
    settings = snap["settings"]
    # What the tab sends: master switch, a mode, a knob, an action, a project.
    settings["enabled"] = True
    settings["fail_policy"] = "closed"
    settings["agents"]["codex"] = False
    settings["holdout_percent"] = 10
    settings["features"]["injection_check"]["mode"] = "on"
    settings["features"]["injection_check"]["timeout_ms"] = 1500
    settings["features"]["generated_guard"]["action"] = "deny"
    # Every S7 key the Personal info card edits.
    settings["features"]["pii_mask"].update(
        mode="on",
        kinds=["email", "national_id", "name"],
        custom_prompt="Customer names and order IDs",
        allow=["support@example.com", "Wardex"],
        gateway=False,
        restore=False,
        timeout_ms=2000,
    )
    settings["llm"]["model"] = "some-model"
    settings["projects"] = [
        {"path": "/tmp/repo", "features": {"bash_risk": {"mode": "off"}}}
    ]
    saved = c.put("/admin/api/agent-hooks", json=settings).json()["settings"]
    assert saved["enabled"] is True and saved["fail_policy"] == "closed"
    assert saved["agents"] == {"claude_code": True, "codex": False}
    assert saved["holdout_percent"] == 10
    assert saved["features"]["injection_check"]["mode"] == "on"
    assert saved["features"]["injection_check"]["timeout_ms"] == 1500
    assert saved["features"]["generated_guard"]["action"] == "deny"
    pii = saved["features"]["pii_mask"]
    assert pii["kinds"] == ["email", "national_id", "name"]
    assert pii["custom_prompt"] == "Customer names and order IDs"
    assert pii["allow"] == ["support@example.com", "Wardex"]
    assert pii["gateway"] is False and pii["restore"] is False
    assert pii["timeout_ms"] == 2000 and pii["max_scan_tokens"] == 6000
    assert saved["llm"]["model"] == "some-model"
    assert saved["projects"][0]["features"] == {"bash_risk": {"mode": "off"}}
    disk = load_hooks_settings(base)
    assert disk.feature("bash_risk", cwd="/tmp/repo")["mode"] == "off"
    assert disk.feature("bash_risk")["mode"] == "on"


@pytest.mark.parametrize("days", [1, 7, 30])
def test_stats_for_each_range(client, days):
    c, _ = client
    # What the tab asks for: the period only.
    stats = c.get(f"/admin/api/agent-hooks/stats?days={days}").json()
    assert stats["days"] == days
    assert set(FEATURE_DEFAULTS) <= set(stats["features"])
    row = stats["features"]["injection_check"]
    for field in ("events", "applied", "decisions", "latency_ms_p95", "eligibility"):
        assert field in row, field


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


JSC = Path(
    "/System/Library/Frameworks/JavaScriptCore.framework/Versions/Current/Helpers/jsc"
)

# What Node has and the bare JavaScriptCore shell lacks, as far as the page's
# script needs it: console, process.exit, AbortController and URLSearchParams
# from an object.
JSC_PRELUDE = r"""
globalThis.console = {log: print, error: (e) => print('ERROR ' + String((e && e.stack) || e))};
globalThis.process = {exit: () => quit()};
globalThis.AbortController = class {
    constructor() { this.signal = {aborted: false}; }
    abort() { this.signal.aborted = true; }
};
globalThis.URLSearchParams = class {
    constructor(init) { this.pairs = Object.entries(init || {}); }
    set(key, value) { this.pairs = this.pairs.filter(p => p[0] !== key).concat([[key, value]]); }
    toString() { return this.pairs.map(p => p.map(encodeURIComponent).join('=')).join('&'); }
};
"""


def _run(script: str):
    """Run `script` with the page's helpers as `H`; its one console.log is the result.

    Node when it is installed, else the JavaScriptCore shell macOS ships.
    """
    node = shutil.which("node")
    if node is not None:
        prelude = f"const H = require({json.dumps(str(HOOKS_JS))});\n"
        command = [node, "-e", prelude + script]
    elif JSC.exists():
        prelude = (
            JSC_PRELUDE
            + f"load({json.dumps(str(HOOKS_JS))});\n"
            + "const H = globalThis.WardexAgentHooks;\n"
        )
        command = [str(JSC), "-e", prelude + script]
    else:
        pytest.skip("Node.js or JavaScriptCore is required for the agent hooks UI tests")
    result = subprocess.run(command, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    # The shell's quit() always exits 0: a failed script shows as non-JSON output.
    try:
        return json.loads(result.stdout)
    except ValueError:
        pytest.fail(result.stdout + result.stderr)


def test_effect_cells():
    out = _run(r"""
const t = (key) => ({
    'agent_hooks.effect.flags': '{count} flagged',
    'agent_hooks.effect.holdout': 'On {on} vs holdout {holdout} per call',
    'agent_hooks.effect.acted_share': '{percent} acted',
}[key] || key);
console.log(JSON.stringify({
    safety: H.guardText({decisions: {allow: 90, ask: 3, deny: 5, flag_helpful: 9}}, 'en'),
    quiet: H.guardText({decisions: {allow: 4, noop: 2}}, 'en'),
    missing: H.guardText(null, 'en'),
    overrides: H.overridesText({override_rate: 0.25, flags: {wrong_block: 2, helpful: 1}}, t, 'en'),
    noOverrides: H.overridesText({overrides: 0, flags: {}}, t, 'en'),
    // Token fields from an older server are ignored.
    holdout: H.holdoutText({on: {applied_per_event: 0.4, tokens_saved_per_event: 120}, holdout: {applied_per_event: 0.05}}, t),
    noHoldout: H.holdoutText(null, t),
    tone: H.eligibilityTone('unknown'),
    calls: H.callTotal({features: {bash_risk: {events: 3, tokens_saved: 50}, injection_check: {events: 4}}}),
    sample: H.sampleSummary({tokens_before: 900, tokens_after: 10, sample: {rule: 'curl|sh', cmd: 'x'}}),
    ms: H.formatMs(12.34),
}));
""")
    assert out["safety"] == "deny 5 · ask 3"
    assert out["quiet"] == "" and out["missing"] == ""
    assert out["overrides"] == "25% · 3 flagged"
    assert out["noOverrides"] == "–"
    assert out["holdout"] == "On 40% acted vs holdout 5% acted per call"
    assert out["noHoldout"] is None
    assert "neutral" in out["tone"]
    assert out["calls"] == 7
    assert out["sample"] == "cmd=x  rule=curl|sh"
    assert out["ms"] == "12.3 ms"


def test_settings_helpers():
    out = _run(r"""
const settings = {
    features: {
        bash_risk: {mode: 'shadow'}, generated_guard: {mode: 'off', action: 'ask'},
        injection_check: {mode: 'off', timeout_ms: 1500}, rule_check: {mode: 'off'},
        cmd_rewrite: {mode: 'off'},
    },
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
    query: H.statsQuery(30),
    badRange: H.statsQuery(3),
    knob: [H.clampKnob('-3'), H.clampKnob('12'), H.clampKnob('x')],
}));
""")
    assert out["allOn"]["bash_risk"]["mode"] == "on"
    assert out["allOn"]["generated_guard"] == {"mode": "on", "action": "ask"}
    # S6 is not a local-model feature: it turns on with the tier off.
    assert out["allOn"]["injection_check"] == {"mode": "on", "timeout_ms": 1500}
    # The local-model feature stays off while that tier is off.
    assert out["allOn"]["rule_check"]["mode"] == "off"
    # A removed feature an older server still reports is left alone.
    assert out["allOn"]["cmd_rewrite"]["mode"] == "off"
    assert out["known"] == ["bash_risk", "injection_check", "generated_guard", "rule_check"]
    assert out["projects"] == [
        {"path": "/repo", "features": {"bash_risk": {"mode": "on"}}}
    ]
    assert out["mode"] == "on" and out["inherit"] == "inherit"
    assert out["afterRemove"] == []
    assert out["same"] is True and out["differ"] is False
    assert out["query"] == "days=30"
    assert out["badRange"] == "days=7"
    assert out["knob"] == [0, 12, 0]


def test_switch_saves_keep_unsaved_knob_edits():
    out = _run(r"""
const calls = [];
const snapshot = (settings) => ({settings, agents: {}, actions: {}, project_files: [], settings_path: '/b/agent_hooks.json'});
let server = {enabled: false, features: {rule_check: {mode: 'shadow', timeout_ms: 3000}}, llm: {enabled: true}, projects: []};
globalThis.document = {hidden: false, documentElement: {lang: 'en'}};
globalThis.t = (k) => k;
globalThis.fetch = async (url, options = {}) => {
    calls.push([options.method || 'GET', url, options.body ? JSON.parse(options.body) : null]);
    if ((options.method || 'GET') === 'PUT') server = JSON.parse(options.body);
    const body = url.includes('/stats') ? {features: {}} : snapshot(JSON.parse(JSON.stringify(server)));
    return {ok: true, status: 200, json: async () => body};
};
(async () => {
    const c = H.agentHooks();
    c.mainTab = 'hooks';
    await c.load();
    c.setKnob('rule_check', 'timeout_ms', '5000');
    const pendingBefore = c.hasPendingChanges();
    await c.setEnabled(true);
    const afterSwitch = {
        sentTimeout: calls.filter(x => x[0] === 'PUT')[0][2].features.rule_check.timeout_ms,
        draftTimeout: c.draft.features.rule_check.timeout_ms,
        draftEnabled: c.draft.enabled,
        pending: c.hasPendingChanges(),
    };
    await c.save();
    console.log(JSON.stringify({
        pendingBefore, afterSwitch,
        saved: server.features.rule_check.timeout_ms,
        enabled: server.enabled,
        pendingAfterSave: c.hasPendingChanges(),
        footer: c.footer(),
        statsUrl: calls.find(x => x[1].includes('/stats'))[1],
    }));
})().catch((e) => { console.error(e); process.exit(1); });
""")
    assert out["pendingBefore"] is True
    # The switch saves the last saved settings plus the switch only.
    assert out["afterSwitch"] == {
        "sentTimeout": 3000,
        "draftTimeout": 5000,
        "draftEnabled": True,
        "pending": True,
    }
    assert out["saved"] == 5000 and out["enabled"] is True
    assert out["pendingAfterSave"] is False
    assert out["footer"] == "agent_hooks.notice.saved"
    # Stats go out with the period only.
    assert out["statsUrl"] == "/admin/api/agent-hooks/stats?days=7"


def test_setup_step_states():
    # The rules of the three setup steps, one for one.
    out = _run(r"""
const on = {llm: {enabled: true, model: ''}};
const both = [{id: 'small'}, {id: 'big'}];
console.log(JSON.stringify({
    tabs: H.TABS.map(t => t.id),
    oldTabs: ['general', 'guard', 'tokens', '', null, 'activity', 'advanced'].map(H.tabOrSetup),
    enable: [
        H.stepState('enable', {settings: {enabled: false}}),
        H.stepState('enable', {settings: {enabled: true}}),
        H.stepState('enable', {settings: {enabled: true}, paused: true}),
        // Paused while off: turning it on is still the thing to do.
        H.stepState('enable', {settings: {enabled: false}, paused: true}),
    ],
    install: [
        H.stepState('install', {agents: {claude: {installed: false}, codex: {installed: false}}}),
        H.stepState('install', {agents: {claude: {installed: true, complete: true}, codex: {installed: false}}}),
        H.stepState('install', {agents: {claude: {installed: true, complete: true}, codex: {installed: true, complete: false}}}),
        H.stepState('install', {}),
    ],
    model: [
        H.stepState('model', {settings: {llm: {enabled: false}}, llmModels: both}),
        H.stepState('model', {settings: on, llmModels: both}),
        H.stepState('model', {settings: on, llmModels: []}),
        H.stepState('model', {settings: {llm: {enabled: true, model: 'big'}}, llmModels: both}),
        H.stepState('model', {settings: {llm: {enabled: true, model: 'gone'}}, llmModels: both}),
        // A server that does not list models: nothing to complain about.
        H.stepState('model', {settings: on, llmModels: null}),
    ],
    active: [H.activeLLMModel(both, ''), H.activeLLMModel(both, 'big'), H.activeLLMModel(both, 'gone'), H.activeLLMModel([], '')],
    status: [H.llmModelStatus(null, ''), H.llmModelStatus(both, ''), H.llmModelStatus(both, 'gone'), H.llmModelStatus([], '')],
    steps: [H.setupSteps({llm: {}}), H.setupSteps({}), H.STEPS],
    installState: [{installed: true, complete: false}, {installed: true}, {installed: false}, null].map(H.installState),
}));
""")
    assert out["tabs"] == ["setup", "activity", "advanced"]
    # Tab ids from older versions open Setup.
    assert out["oldTabs"] == ["setup"] * 5 + ["activity", "advanced"]
    assert out["enable"] == ["todo", "done", "attention", "todo"]
    assert out["install"] == ["todo", "done", "attention", "todo"]
    assert out["model"] == ["todo", "done", "attention", "done", "attention", "done"]
    # Automatic takes the first (smallest) loaded model.
    assert out["active"] == ["small", "big", None, None]
    assert out["status"] == [
        {"key": "unknown", "model": ""},
        {"key": "using", "model": "small"},
        {"key": "saved_not_loaded", "model": "gone"},
        {"key": "none", "model": ""},
    ]
    assert out["steps"] == [
        ["enable", "install", "model"], ["enable", "install"], ["enable", "install", "model"],
    ]
    assert out["installState"] == ["reinstall", "installed", "not_installed", "not_installed"]


def test_protection_switch_helpers():
    out = _run(r"""
const settings = {
    features: {
        bash_risk: {mode: 'off'}, secret_scan: {mode: 'on'}, injection_check: {mode: 'shadow'},
        rule_check: {mode: 'off'},
    },
    llm: {enabled: false},
};
const recommended = {bash_risk: 'on', secret_scan: 'on', injection_check: 'shadow', rule_check: 'shadow'};
const all = H.knownFeatures(settings);
const stats = {features: {bash_risk: {events: 9, applied: 3}, injection_check: {events: 2, applied: 1}}};
console.log(JSON.stringify({
    toggle: ['on', 'shadow', 'off'].map(H.protectionToggle),
    mode: [H.protectionMode(true), H.protectionMode(false)],
    needsLLM: H.FEATURES.filter(H.needsLLM).map(f => f.code),
    blockedOff: H.FEATURES.filter(f => H.protectionBlocked({llm: {enabled: false}}, f)).map(f => f.code),
    blockedOn: H.FEATURES.filter(f => H.protectionBlocked({llm: {enabled: true}}, f)).map(f => f.code),
    off: H.offRecommended(settings, recommended, all).map(f => f.code),
    calls: H.callTotal(stats, all.map(f => f.id)), acted: H.actedTotal(stats, all.map(f => f.id)),
}));
""")
    # On is on; Shadow shows as off and "Measuring"; the switch sends on / off.
    assert out["toggle"] == [
        {"on": True, "measuring": False},
        {"on": False, "measuring": True},
        {"on": False, "measuring": False},
    ]
    assert out["mode"] == ["on", "off"]
    # Only the features that are nothing without the local model get locked.
    assert out["needsLLM"] == ["S3", "Q1"]
    assert out["blockedOff"] == ["S3", "Q1"] and out["blockedOn"] == []
    assert out["off"] == ["S1", "S3"]
    assert out["calls"] == 11 and out["acted"] == 4


def test_component_steps_pause_protections_and_reset():
    out = _run(r"""
const calls = [];
let server = {
    enabled: false,
    features: {
        bash_risk: {mode: 'off'}, generated_guard: {mode: 'shadow', action: 'ask'},
        injection_check: {mode: 'off', timeout_ms: 1500}, rule_check: {mode: 'off', timeout_ms: 3000},
    },
    llm: {enabled: false}, projects: [],
};
let pause = {paused: false};
let agents = {claude: {installed: false, path: '/h/.claude/settings.json'}, codex: {installed: false}};
const recommended = {bash_risk: 'on', generated_guard: 'on', injection_check: 'on', rule_check: 'off'};
const snapshot = () => ({settings: JSON.parse(JSON.stringify(server)), agents,
    actions: {generated_guard: ['ask', 'deny']}, project_files: [], settings_path: '/b/agent_hooks.json',
    recommended_modes: recommended, pause, llm_models: []});
globalThis.document = {hidden: false, documentElement: {lang: 'en'}};
globalThis.t = (k) => k;
globalThis.confirm = (message) => { calls.push(['confirm', message]); return true; };
globalThis.localStorage = {getItem: () => 'tokens', setItem: () => {}};
globalThis.fetch = async (url, options = {}) => {
    const method = options.method || 'GET';
    const body = options.body ? JSON.parse(options.body) : null;
    if (method !== 'GET') calls.push([method, url.replace('/admin/api/agent-hooks', ''), body]);
    if (method === 'PUT') server = body;
    if (url.endsWith('/pause')) pause = {paused: body.paused, by: 'web'};
    if (url.endsWith('/reset-modes')) Object.keys(recommended).forEach((id) => { server.features[id].mode = recommended[id]; });
    if (url.endsWith('/install/claude')) agents = Object.assign({}, agents, {claude: {installed: true, complete: false}});
    if (url.endsWith('/uninstall/claude')) agents = Object.assign({}, agents, {claude: {installed: false}});
    const reply = url.includes('/stats')
        ? {features: {bash_risk: {events: 5, applied: 2}, injection_check: {events: 3, applied: 1}}}
        : snapshot();
    return {ok: true, status: 200, json: async () => reply};
};
const modes = () => Object.fromEntries(Object.entries(server.features).map(([k, v]) => [k, v.mode]));
const info = (id) => H.FEATURES.find(f => f.id === id);
(async () => {
    const c = H.agentHooks();
    // A stored "tokens" tab from before opens Setup.
    const initial = c.hooksTab;
    c.mainTab = 'hooks';
    await c.load();
    const states = [c.steps().map(s => c.stepState(s))];
    const subtitles = [c.enableSubtitle()];
    await c.setEnabled(true);
    states.push(c.steps().map(s => c.stepState(s)));
    subtitles.push(c.enableSubtitle());
    // Pause, then Resume: the marker file is the server's, not a setting.
    await c.setPaused(true);
    states.push(c.steps().map(s => c.stepState(s)));
    subtitles.push(c.enableSubtitle());
    const paused = c.paused();
    await c.setPaused(false);
    // Install: a partial install asks for a reinstall, not a removal.
    const claude = H.AGENTS.find(a => a.install === 'claude');
    const agentBefore = [c.agentState(claude), c.agentActionLabel(claude), c.agentPath(claude)];
    await c.toggleInstall(claude);
    const agentPartial = [c.agentState(claude), c.agentActionLabel(claude), c.stepState('install')];
    await c.toggleInstall(claude);
    c.setHooksTab('tokens');
    const afterBadTab = c.hooksTab;
    // Protections: Shadow reads as off + Measuring; the switch sends on / off.
    const s4 = info('generated_guard');
    const before = [c.protectionOn(s4), c.measuring(s4)];
    await c.setProtection(s4, !c.protectionOn(s4));
    const afterOn = modes().generated_guard;
    await c.setProtection(s4, !c.protectionOn(s4));
    const afterOff = modes().generated_guard;
    // S3 is locked while the local-model tier is off.
    const s3 = info('rule_check');
    const blocked = [c.blocked(s3), c.protectionNote(s3), c.modeSublabel(s3)];
    await c.setProtection(s3, true);
    const s3Mode = modes().rule_check;
    const off = c.offRecommended().map(f => f.code);
    const tuning = c.tuningRows().map(r => [r.id, !!r.llm]);
    await c.resetModes();
    const afterReset = modes();
    const notice = c.notice;
    await c.setAll('shadow');
    console.log(JSON.stringify({
        initial, afterBadTab, steps: c.steps(), states, subtitles, paused,
        agentBefore, agentPartial, before, afterOn, afterOff, blocked, s3Mode, off, tuning,
        afterReset, notice, afterSetAll: modes(), total: c.totalLine(),
        posts: calls.filter(x => x[0] === 'POST').map(x => [x[1], x[2]]),
        confirms: calls.filter(x => x[0] === 'confirm').length,
    }));
})().catch((e) => { console.error(e); process.exit(1); });
""")
    assert out["initial"] == "setup" and out["afterBadTab"] == "setup"
    assert out["steps"] == ["enable", "install", "model"]
    assert out["states"] == [
        ["todo", "todo", "todo"],
        ["done", "todo", "todo"],
        ["attention", "todo", "todo"],
    ]
    assert out["subtitles"] == [
        "agent_hooks.step.enable.off",
        "agent_hooks.step.enable.on",
        "agent_hooks.step.enable.paused.sub",
    ]
    assert out["paused"] is True
    assert out["agentBefore"] == [
        "not_installed", "agent_hooks.agent.install", "/h/.claude/settings.json",
    ]
    assert out["agentPartial"] == ["reinstall", "agent_hooks.agent.reinstall", "attention"]
    assert out["before"] == [False, True]
    assert out["afterOn"] == "on" and out["afterOff"] == "off"
    assert out["blocked"][0] is True
    assert out["blocked"][1] == "agent_hooks.protection.needs_llm"
    assert out["blocked"][2].endswith("agent_hooks.modes.needs_llm")
    assert out["s3Mode"] == "off"
    assert out["off"] == ["S1", "S6", "S4"]
    # Every knob of a feature the server has; the local-model ones are marked.
    assert out["tuning"] == [
        ["generated_action", False],
        ["injection_timeout", True],
        ["rule_timeout", True],
    ]
    assert out["afterReset"] == {
        "bash_risk": "on", "generated_guard": "on",
        "injection_check": "on", "rule_check": "off",
    }
    assert out["notice"] == "agent_hooks.notice.modes_reset"
    # Set all reaches S6 but leaves S3 alone while the local-model tier is off.
    assert out["afterSetAll"] == {
        "bash_risk": "shadow", "generated_guard": "shadow",
        "injection_check": "shadow", "rule_check": "off",
    }
    assert out["total"] == "agent_hooks.effect.total.protection"
    # Pause, the two installs and the reset each went to their own route.
    assert out["posts"] == [
        ["/pause", {"paused": True}],
        ["/pause", {"paused": False}],
        ["/install/claude", None],
        ["/install/claude", None],
        ["/reset-modes", None],
    ]
    assert out["confirms"] == 1


# ------------------------------------------------- model picker and S7 card


def test_model_picker_and_personal_info_settings_markup():
    html = TEMPLATE.read_text(encoding="utf-8")
    # The model is a picker fed by llm_models, in step 3 of Setup.
    assert 'id="hooks-llm-model" type="text"' not in html
    step = html[html.index('data-step="model"') :]
    step = step[: step.index("</li>")]
    picker = step[step.index('<select id="hooks-llm-model"') :]
    picker = picker[: picker.index("</select>")]
    assert "llmModelOptions()" in picker and "llmModelLabel(option)" in picker
    assert "setLLMModel($event.target.value)" in picker
    # One status line: which model answers, or why none does.
    assert 'x-text="llmModelStatus()"' in step
    # S7's settings open under its switch, behind "Customize…".
    protections = html[html.index('aria-labelledby="hooks-protections-title"') :]
    protections = protections[: protections.index("</section>")]
    assert 'x-show="canCustomizePII(info)" @click="customizePII = !customizePII"' in protections
    assert 'aria-controls="hooks-pii-settings"' in protections
    card = protections[protections.index('<template x-if="showPIISettings(info)">') :]
    assert '<fieldset id="hooks-pii-settings"' in card
    # Kinds as checkboxes in two rows; the model row greys out with the tier off.
    assert card.count('type="checkbox"') == 1 and "piiKinds({{ llm }})" in card
    assert "agent_hooks.pii.kinds.pattern" in card and "agent_hooks.pii.kinds.model" in card
    assert ':disabled="!llmEnabled()"' in card and "agent_hooks.protection.needs_llm" in card
    # Custom prompt: a textarea with a 600-character cap and a counter.
    assert 'id="hooks-pii-prompt"' in card and ':maxlength="H.PII_PROMPT_MAX"' in card
    assert "piiPromptCount()" in card and "setPIIPrompt($event.target.value)" in card
    # Never hide: parsed into the draft (Apply).
    assert 'id="hooks-pii-allow"' in card and "setPIIAllow($event.target.value)" in card
    # gateway / restore switches save at once.
    assert "setPIIFlag('gateway'" in card and "setPIIFlag('restore'" in card


def test_model_options_and_pii_helpers():
    out = _run(r"""
const t = (key) => ({
    'agent_hooks.llm_model.automatic': 'Automatic (smallest loaded model)',
    'agent_hooks.llm_model.not_loaded': '{model} (not loaded — checks fall back to pattern rules)',
}[key] || key);
const models = [{id: 'small', size: 536870912}, {id: 'big', size: 4617089843}, {id: 'small', size: 1}];
const labels = (saved, list) => H.llmModelOptions(list, saved).map(o => [o.value, o.kind, H.llmModelLabel(o, t)]);
const settings = {features: {pii_mask: {mode: 'shadow', kinds: ['email', 'name']}}};
H.setPIIKind(settings, 'address', true);
H.setPIIKind(settings, 'phone', true);
const added = settings.features.pii_mask.kinds.slice();
H.setPIIKind(settings, 'name', false);
H.setPIIKind(settings, 'address', false);
H.setPIIKind(settings, 'phone', false);
H.setPIIKind(settings, 'email', false);  // the last kind stays on
console.log(JSON.stringify({
    auto: labels('', models),
    saved: labels('big', models),
    gone: labels('gone-model', models),
    empty: labels('', []),
    missing: labels('', null),
    unknownSize: labels('', [{id: 'x'}]),
    added, last: settings.features.pii_mask.kinds,
    defaultKinds: H.piiKinds({features: {pii_mask: {mode: 'on'}}}),
    noFeature: H.piiKinds({features: {}}),
    allow: [H.parseAllowList(' a@b.c, Wardex, ,Wardex,'), H.parseAllowList('Doe, Jane\nb\n'), H.parseAllowList('')],
    roundTrip: [['a', 'b'], ['Doe, Jane'], ['Doe, Jane', 'b'], []].map(l => H.parseAllowList(H.formatAllowList(l))),
    format: H.formatAllowList(['a', 'b']),
    guard: H.guardText({decisions: {pass: 50, llm_clear: 9, mask: 4, gateway_mask: 7, restore: 2, restore_unknown: 1}}, 'en'),
}));
""")
    assert out["auto"] == [
        ["", "automatic", "Automatic (smallest loaded model)"],
        ["small", "loaded", "small · 0.5 GB"],
        ["big", "loaded", "big · 4.3 GB"],
    ]
    assert out["saved"] == out["auto"]
    assert out["gone"][-1] == [
        "gone-model", "not_loaded", "gone-model (not loaded — checks fall back to pattern rules)",
    ]
    assert len(out["gone"]) == 4
    assert out["empty"] == out["missing"] == [["", "automatic", "Automatic (smallest loaded model)"]]
    assert out["unknownSize"][1] == ["x", "loaded", "x"]
    # Canonical order whatever the click order.
    assert out["added"] == ["email", "phone", "name", "address"]
    assert out["last"] == ["email"]
    assert out["defaultKinds"] == ["email", "phone", "card", "national_id", "name", "age", "address"]
    assert out["noFeature"] == []
    assert out["allow"] == [["a@b.c", "Wardex"], ["Doe, Jane", "b"], []]
    assert out["roundTrip"] == [["a", "b"], ["Doe, Jane"], ["Doe, Jane", "b"], []]
    assert out["format"] == "a, b"
    # S7's decisions show in the Guard column; pass and llm_clear stay quiet.
    assert out["guard"] == "gateway_mask 7 · mask 4"


def test_model_picker_saves_at_once_and_text_fields_wait_for_apply():
    out = _run(r"""
const puts = [];
let models = [];
let server = {
    enabled: true,
    features: {
        pii_mask: {mode: 'shadow', kinds: ['email', 'phone', 'card', 'national_id', 'name', 'age', 'address'],
                   custom_prompt: '', allow: [], gateway: true, restore: true, timeout_ms: 3000, max_scan_tokens: 6000},
        rule_check: {mode: 'off', timeout_ms: 3000},
    },
    llm: {enabled: true, model: '', max_tokens: 256}, projects: [],
};
const snapshot = (settings) => ({settings, agents: {}, actions: {}, project_files: [],
    settings_path: '/b/agent_hooks.json', llm_models: models});
globalThis.document = {hidden: false, documentElement: {lang: 'en'}};
globalThis.t = (k) => k;
globalThis.fetch = async (url, options = {}) => {
    if ((options.method || 'GET') === 'PUT') { server = JSON.parse(options.body); puts.push(server); }
    const body = url.includes('/stats') ? {features: {}} : snapshot(JSON.parse(JSON.stringify(server)));
    return {ok: true, status: 200, json: async () => body};
};
(async () => {
    const c = H.agentHooks();
    c.mainTab = 'hooks';
    await c.load();
    const noneLoaded = c.stepState('model');
    // Unsaved text edits sit in the draft.
    c.setPIIPrompt('x'.repeat(700));
    c.setPIIAllow('a@b.c, Wardex,');
    const pending = c.hasPendingChanges();
    // A model loads elsewhere; the periodic refresh picks it up and keeps the draft.
    models = [{id: 'small-model', size: 536870912}];
    await c.refreshStats();
    const afterRefresh = {
        options: c.llmModelOptions().map(o => o.value),
        modelStep: c.stepState('model'),
        status: c.llmModelStatus(),
        promptLength: c.draft.features.pii_mask.custom_prompt.length,
        count: c.piiPromptCount(),
        allowText: c.piiAllowText(),
    };
    // The picker saves at once, without the unsaved text.
    await c.setLLMModel('small-model');
    const pickerPut = puts[puts.length - 1];
    // Kinds and switches save at once too.
    await c.setPIIKind('name', false);
    await c.setPIIFlag('gateway', false);
    const switchPut = puts[puts.length - 1];
    const stillPending = c.hasPendingChanges();
    await c.save();
    console.log(JSON.stringify({
        hasPII: c.hasPII(), noneLoaded, pending, afterRefresh,
        pickerModel: pickerPut.llm.model, pickerPrompt: pickerPut.features.pii_mask.custom_prompt,
        switchKinds: switchPut.features.pii_mask.kinds, switchGateway: switchPut.features.pii_mask.gateway,
        switchAllow: switchPut.features.pii_mask.allow,
        stillPending, draftModel: c.llmModel(),
        saved: server.features.pii_mask, savedModel: server.llm.model,
        pendingAfterSave: c.hasPendingChanges(),
        locked: [c.piiKindLocked('email'), c.piiFlag('restore'), c.piiFlag('gateway')],
    }));
})().catch((e) => { console.error(e); process.exit(1); });
""")
    assert out["hasPII"] is True
    # The tier is on with nothing loaded: step 3 needs attention.
    assert out["noneLoaded"] == "attention" and out["pending"] is True
    assert out["afterRefresh"] == {
        "options": ["", "small-model"],
        "modelStep": "done",
        "status": "agent_hooks.step.model.using",
        "promptLength": 600,
        "count": "600/600",
        "allowText": "a@b.c, Wardex",
    }
    assert out["pickerModel"] == "small-model" and out["pickerPrompt"] == ""
    assert out["switchKinds"] == ["email", "phone", "card", "national_id", "age", "address"]
    assert out["switchGateway"] is False and out["switchAllow"] == []
    assert out["stillPending"] is True and out["draftModel"] == "small-model"
    saved = out["saved"]
    assert saved["custom_prompt"] == "x" * 600
    assert saved["allow"] == ["a@b.c", "Wardex"]
    assert saved["kinds"] == ["email", "phone", "card", "national_id", "age", "address"]
    assert saved["gateway"] is False and saved["restore"] is True
    assert out["savedModel"] == "small-model"
    assert out["pendingAfterSave"] is False
    assert out["locked"] == [False, True, False]


def test_saving_keeps_changes_made_elsewhere():
    # The app once turned the local-model tier back off by saving the copy
    # it loaded; the page merges its own edits onto the server's settings.
    out = _run(r"""
const base = {enabled: true, llm: {enabled: false}, features: {pii_mask: {mode: 'shadow', timeout_ms: 3000, custom_prompt: ''}}};
const server = {enabled: true, llm: {enabled: true}, features: {pii_mask: {mode: 'on', timeout_ms: 3000, custom_prompt: ''}}};
const mine = {enabled: true, llm: {enabled: false}, features: {pii_mask: {mode: 'shadow', timeout_ms: 5000, custom_prompt: 'order IDs'}}};
console.log(JSON.stringify(H.mergeSettings(server, base, mine)));
""")
    assert out["llm"]["enabled"] is True
    assert out["features"]["pii_mask"] == {
        "mode": "on", "timeout_ms": 5000, "custom_prompt": "order IDs"
    }
