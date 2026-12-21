# SPDX-License-Identifier: Apache-2.0
"""Claude Code and Codex routing in Settings > Integrations
(templates/dashboard/_gateway.html, static/js/gateway.js)."""

import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader

from wardex.api import gateway_routes
from wardex.settings import CODEX_ROUTE_MODES

WEB = Path(__file__).resolve().parents[1] / "wardex_web"
GATEWAY_JS = WEB / "static/js/gateway.js"
DASHBOARD_JS = WEB / "static/js/dashboard.js"
TEMPLATE = WEB / "templates/dashboard/_gateway.html"
I18N_DIR = WEB / "i18n"
EN = json.loads((I18N_DIR / "en.json").read_text(encoding="utf-8"))
JSC = Path(
    "/System/Library/Frameworks/JavaScriptCore.framework/Versions/Current/Helpers/jsc"
)


def _render() -> str:
    env = Environment(loader=FileSystemLoader(WEB / "templates"), autoescape=True)
    missing = []
    env.globals["t"] = lambda key: EN.get(key) or missing.append(key) or key
    html = env.get_template("dashboard/_gateway.html").render()
    assert missing == []
    return html


class _Ids(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids, self.refs = [], []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            self.ids.append(attrs["id"])
        self.refs += [attrs[k] for k in ("for", "aria-labelledby") if k in attrs]


# ------------------------------------------------------------------ markup


def test_section_is_in_integrations_and_loads_before_alpine():
    settings = (WEB / "templates/dashboard/_settings.html").read_text(encoding="utf-8")
    assert settings.index("activeTab === 'integrations'\"") < settings.index(
        '{% include "dashboard/_gateway.html" %}'
    )
    page = (WEB / "templates/dashboard.html").read_text(encoding="utf-8")
    assert page.index("js/gateway.js") < page.index("js/dashboard.js")
    # The Status page's Claude and Codex tiles link here.
    apps = (WEB / "templates/dashboard/blocks/_applications.html").read_text(
        encoding="utf-8"
    )
    assert apps.count("{{ routing_link() }}") == 2


def test_controls_are_labelled_and_ids_unique():
    parser = _Ids()
    parser.feed(_render())
    assert len(parser.ids) == len(set(parser.ids))
    assert parser.refs and set(parser.refs) <= set(parser.ids)


def test_api_key_is_never_rendered():
    html = _render()
    field = re.search(r'<input type="password" id="gw-claude-key".*?>', html, re.S)
    assert field and 'autocomplete="off"' in field[0]
    assert "api_key.last4" not in html and "apiKey().last4" in html


def test_component_does_not_hide_dashboard_members():
    """The component is nested in dashboard(); a member with the same name
    would hide the dashboard's from its own getters (llmModels reads models)."""
    member = re.compile(r"^            (?:async |get )?([A-Za-z_]\w*)(?:\(|:)", re.M)
    source = GATEWAY_JS.read_text(encoding="utf-8")
    ours = set(member.findall(source[source.index("function gatewaySettings()") :]))
    theirs = set(member.findall(DASHBOARD_JS.read_text(encoding="utf-8")))
    assert "modelChoices" in ours and "models" in theirs
    assert ours & theirs == {"init"}


def test_patches_use_fields_the_server_accepts():
    source = TEMPLATE.read_text(encoding="utf-8") + GATEWAY_JS.read_text(
        encoding="utf-8"
    )
    claude = set(re.findall(r"saveClaude\(\{ (\w+):", source))
    codex = set(re.findall(r"saveCodex\(\{ (\w+):", source))
    assert claude == set(gateway_routes._EDITABLE) - {"upstream_url"} | {
        gateway_routes._KEY_FIELD
    }
    assert codex == {"route_mode", "local_model", "proactive_threshold"}


# -------------------------------------------------------------------- i18n


def test_every_key_is_translated_and_used():
    source = "".join(
        p.read_text(encoding="utf-8")
        for p in (
            TEMPLATE,
            GATEWAY_JS,
            WEB / "templates/dashboard/blocks/_applications.html",
        )
    )
    used = set(re.findall(r"'(settings\.gateway\.[a-z0-9_.]*[a-z0-9])'", source))
    used |= {f"settings.gateway.claude.route.{r}.hint" for r in ("local", "claude", "auto")}
    used |= {f"settings.gateway.codex.route.{r}.hint" for r in CODEX_ROUTE_MODES}
    used |= {
        f"settings.gateway.count.{k}"
        for k in ("cloud", "api_key", "local", "fallback", "error")
    }
    keys = {k for k in EN if k.startswith("settings.gateway.")}
    assert used == keys
    vi = json.loads((I18N_DIR / "vi.json").read_text(encoding="utf-8"))
    assert list(vi) == list(EN)
    for key in keys:
        assert vi[key], key
        assert set(re.findall(r"\{\w+\}", vi[key])) == set(
            re.findall(r"\{\w+\}", EN[key])
        ), key


# ------------------------------------------------------------ JS behaviour


def _run(script: str):
    """Run `script` with the helpers as `G`; its one console.log is the result."""
    node = shutil.which("node")
    if node is not None:
        prelude = f"require({json.dumps(str(GATEWAY_JS))});\n"
        command = [node, "-e"]
    elif JSC.exists():
        prelude = (
            "globalThis.console = {log: print};\n"
            f"load({json.dumps(str(GATEWAY_JS))});\n"
        )
        command = [str(JSC), "-e"]
    else:
        pytest.skip("Node.js or JavaScriptCore is required for the gateway UI tests")
    prelude += "const G = globalThis.WardexGateway;\n"
    result = subprocess.run(
        [*command, prelude + script], capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stdout + result.stderr
    # The shell's quit() always exits 0: a failed script shows as non-JSON output.
    try:
        return json.loads(result.stdout)
    except ValueError:
        pytest.fail(result.stdout + result.stderr)


def test_helpers():
    out = _run(r"""
const t = key => key.split('.').pop();
console.log(JSON.stringify({
    thresholds: [0.9, 0.95, 1, 0.5].map(G.thresholdKey),
    chain: G.parseChain(' a ,b,, a\nc'),
    caps: ['', '200,000', '200 000', '1.500.000', '75000', '1.5M', '-5', '1.5'].map(G.parseCap),
    options: G.modelOptions(['m1', 'm1', 'm2'], 'gone'),
    listed: G.modelOptions(['m1'], 'm1').length,
    claudeEmpty: G.claudeWindows({buckets: {}}),
    claude: G.claudeWindows({buckets: {'5h': {utilization: 0.83, reset: 9}, '7d_opus': {utilization: 0.2}, x: {}}})
        .map(w => [w.label, w.fraction, w.reset]),
    codexEmpty: G.codexWindows(null).map(w => w.label),
    codex: G.codexWindows({active_limit: 'b', limits: {
        codex: {primary: {used_percent: 1}},
        b: {secondary: {used_percent: 120, label: 'weekly'}, primary: {used_percent: 42, label: '5h', reset: 7}},
    }}).map(w => [w.label, w.fraction, w.reset]),
    width: G.barWidth(1.2),
    percent: [G.percent(null), G.percent(0.834)],
    counts: G.countsText({cloud: 12, local: 0, api_key: 3}, t, 'en'),
    event: G.eventText({model: 'm', detail: ''}),
    usageNone: G.usageText({today: {requests: 0}}, t, 'en'),
    usage: G.usageText({today: {requests: 2, input_tokens: 1000, cache_creation_input_tokens: 200, output_tokens: 30}},
        () => '{requests}/{input}/{output}', 'en'),
}));
""")
    assert out["thresholds"] == ["90", "95", "100", ""]
    assert out["chain"] == ["a", "b", "c"]
    assert out["caps"] == [0, 200000, 200000, 1500000, 75000, None, None, None]
    assert [o["value"] for o in out["options"]] == ["", "m1", "m2", "gone"]
    assert [o["missing"] for o in out["options"]] == [False, False, False, True]
    assert out["listed"] == 2
    assert [w["fraction"] for w in out["claudeEmpty"]] == [None, None]
    assert out["claude"] == [["5h", 0.83, 9], ["7d", None, None], ["7d opus", 0.2, None]]
    assert out["codexEmpty"] == ["5h", "weekly"]
    assert out["codex"] == [["5h", 0.42, 7], ["weekly", 1.2, None]]
    assert out["width"] == 100 and out["percent"] == ["–", "83%"]
    assert out["counts"] == "cloud 12 · api_key 3"
    assert out["event"] == "m"
    assert out["usageNone"] == "" and out["usage"] == "2/1,200/30"


COMPONENT = r"""
const server = {
    config: {mode: 'claude', fallback_chain: ['a'], local_model: null, proactive_threshold: 0.95,
             api_key_fallback: false, api_key: {configured: false}, api_key_daily_token_limit: 0},
    quota: {buckets: {}}, counters: {},
    codex: {config: {mode: 'codex', local_model: 'old', proactive_threshold: 0.95}, quota: {}, counters: {}},
};
const copy = v => JSON.parse(JSON.stringify(v));
const calls = [];
let fail = null, gate = null;
globalThis.fetch = async (url, options) => {
    const body = options.body ? JSON.parse(options.body) : null;
    calls.push([options.method, url, body]);
    if (options.method === 'GET') {
        const seen = copy(server);
        if (gate) await gate;
        return {ok: true, status: 200, json: async () => seen};
    }
    if (fail) return {ok: false, status: 422, json: async () => ({detail: fail})};
    const config = url.endsWith('/codex') ? server.codex.config : server.config;
    for (const [key, value] of Object.entries(body)) config[key === 'route_mode' ? 'mode' : key] = value;
    return {ok: true, status: 200, json: async () => copy(url.endsWith('/codex') ? server.codex : server)};
};
const ui = gatewaySettings();
ui.globalSettings = {claude_code: {mode: 'cloud'}, integrations: {codex_model: 'old'}};
"""


def test_saves_keep_the_dashboard_copy_in_step():
    out = _run(
        COMPONENT
        + r"""
(async () => {
    await ui.load();
    ui.setClaudeRoute('claude');  // already there: no request
    ui.setClaudeRoute('local');
    await ui.saveCodex({local_model: 'new'});
    ui.keyInput = '  sk-ant-api-x ';
    const saving = ui.saveKey();
    const typed = ui.keyInput;
    await saving;
    ui.capInput = '1.5M';
    ui.saveCap();
    const invalid = ui.capInvalid;
    ui.capInput = '1,000';
    ui.saveCap();
    await ui._queue;
    console.log(JSON.stringify({puts: calls.filter(c => c[0] === 'PUT').map(c => c.slice(1)),
        parent: ui.globalSettings, typed, invalid, stillInvalid: ui.capInvalid, cap: ui.capInput}));
})();
"""
    )
    base = "/admin/api/gateway"
    assert out["puts"] == [
        [base, {"route_mode": "local"}],
        [base + "/codex", {"local_model": "new"}],
        [base, {"anthropic_api_key": "sk-ant-api-x"}],
        [base, {"api_key_daily_token_limit": 1000}],
    ]
    # The dashboard posts these with other settings; stale ones would undo the save.
    assert out["parent"]["claude_code"]["mode"] == "local"
    assert out["parent"]["integrations"]["codex_model"] == "new"
    assert out["typed"] == ""
    assert out["invalid"] is True and out["stillInvalid"] is False
    assert out["cap"] == "1000"


def test_refresh_keeps_typing_and_never_undoes_a_save():
    out = _run(
        COMPONENT
        + r"""
(async () => {
    await ui.load();
    ui.chainText = 'a, half';
    server.config.fallback_chain = ['b'];
    await ui.load();
    const typing = ui.chainText;
    ui.chainText = 'b';
    server.config.fallback_chain = ['c'];
    await ui.load();
    const followed = ui.chainText;
    // A refresh answered after a save carries the old route: dropped.
    let open;
    gate = new Promise(resolve => { open = resolve; });
    const slow = ui.load();
    await ui.saveClaude({route_mode: 'auto'});
    open();
    await slow;
    gate = null;
    const route = ui.claudeRoute();
    fail = 'nope';
    await ui.saveClaude({route_mode: 'local'});
    console.log(JSON.stringify({typing, followed, route, after: ui.claudeRoute(), error: ui.errors.claude}));
})();
"""
    )
    assert out == {
        "typing": "a, half",
        "followed": "c",
        "route": "auto",
        "after": "auto",
        "error": "nope",
    }
