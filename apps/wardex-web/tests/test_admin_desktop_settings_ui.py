# SPDX-License-Identifier: Apache-2.0
"""Dashboard controls for the settings the removed macOS app used to own.

Server aliases, auto-start on launch (desktop app only), the ModelScope
mirror endpoint and the throughput bench warm-up mode.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from wardex.admin.benchmark import BenchmarkWarmupMode

ROOT = Path(__file__).resolve().parents[1] / "wardex_web"
DASHBOARD_JS = ROOT / "static/js/dashboard.js"
SETTINGS = (ROOT / "templates/dashboard/_settings.html").read_text()
BENCH = (ROOT / "templates/dashboard/_bench.html").read_text()
DASHBOARD = (ROOT / "templates/dashboard.html").read_text()
JSC = Path(
    "/System/Library/Frameworks/JavaScriptCore.framework/Versions/Current/Helpers/jsc"
)

NEW_KEYS = (
    "settings.server.aliases",
    "settings.server.aliases_hint",
    "settings.server.auto_start_on_launch",
    "settings.server.auto_start_on_launch_hint",
    "settings.modelscope.endpoint",
    "settings.modelscope.endpoint_hint",
    "bench.config.warmup_mode",
    "bench.config.warmup.quick",
    "bench.config.warmup.ane_2048",
    "bench.config.warmup_hint",
)

# Globals the page's script reads, then the script itself, in Node or in the
# JavaScriptCore shell macOS ships. `requests` collects every fetch.
PRELUDE = r"""
globalThis.localStorage = {getItem: () => null, setItem() {}, removeItem() {}};
globalThis.THEME_STORAGE_KEY = 'theme';
globalThis.ENHANCED_READABILITY_KEY = 'readability';
globalThis.window = {t: key => key, location: {href: ''}};
globalThis.navigator = {language: 'en'};
globalThis.document = {};
globalThis.setTimeout = () => 0;
globalThis.requests = [];
globalThis.responses = {};
globalThis.fetch = async (url, options = {}) => {
    requests.push({url, method: options.method || 'GET',
                   body: options.body ? JSON.parse(options.body) : null});
    const data = responses[url] || {};
    return {ok: true, status: 200, json: async () => data};
};
"""

JSC_PRELUDE = r"""
globalThis.console = {log: print, error: () => {}};
"""


def _run(script: str):
    """Run `script` against the dashboard; its one console.log is the result."""
    node = shutil.which("node")
    if node is not None:
        loader = (
            "require('node:vm').runInThisContext(require('node:fs').readFileSync("
            f"{json.dumps(str(DASHBOARD_JS))}, 'utf8'));\n"
        )
        command = [node, "-e", PRELUDE + loader + script]
    elif JSC.exists():
        loader = f"load({json.dumps(str(DASHBOARD_JS))});\n"
        command = [str(JSC), "-e", JSC_PRELUDE + PRELUDE + loader + script]
    else:
        pytest.skip("Node.js or JavaScriptCore is required for dashboard behavior tests")
    result = subprocess.run(command, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    # The shell's quit() always exits 0: a failed script shows as non-JSON output.
    try:
        return json.loads(result.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        pytest.fail(result.stdout + result.stderr)


def _settings_response(supervised: bool) -> str:
    return json.dumps(
        {
            "server": {
                "host": "127.0.0.1",
                "port": 8000,
                "server_aliases": ["wardex.local"],
                "auto_start_on_launch": False,
                "supervised": supervised,
            },
            "model": {"model_dirs": ["/models"]},
            "modelscope": {"endpoint": "https://ms-mirror.example"},
        }
    )


def _save_payload(supervised: bool) -> dict:
    return _run(
        f"responses['/admin/api/global-settings'] = {_settings_response(supervised)};\n"
        + r"""
(async () => {
    const state = dashboard();
    for (const name of ['loadStats', 'loadModels', 'loadServerInfo']) {
        state[name] = async () => { requests.push({url: name}); };
    }
    await state.loadGlobalSettings();
    const loaded = JSON.parse(JSON.stringify(state.globalSettings));
    state.globalSettings.server.server_aliases =
        state.parseServerAliases(' wardex.local, 10.0.0.5 ,, wardex.local\nbox.lan ');
    await state.saveGlobalSettings();
    const post = requests.find(r => r.method === 'POST');
    console.log(JSON.stringify({
        loaded,
        error: state.saveError,
        body: post && post.body,
        refreshedServerInfo: requests.some(r => r.url === 'loadServerInfo'),
    }));
})().catch(e => console.log(String((e && e.stack) || e)));
"""
    )


def test_server_section_has_aliases_and_desktop_only_auto_start():
    aliases = SETTINGS[SETTINGS.index('id="settings-server-aliases"') :]
    aliases = aliases[: aliases.index(">")]
    assert "globalSettings.server.server_aliases" in aliases
    assert "parseServerAliases($event.target.value)" in aliases

    start = SETTINGS.index("t('settings.server.auto_start_on_launch')")
    row = SETTINGS[SETTINGS.rindex("<div", 0, SETTINGS.rindex("<div", 0, start)) : start]
    assert 'x-show="globalSettings.server.supervised"' in row
    assert 'globalSettings.server.auto_start_on_launch = !globalSettings.server.auto_start_on_launch' in SETTINGS
    # Both rows live in the Server section, before the Model section.
    server = SETTINGS[SETTINGS.index('id="settings-server"') : SETTINGS.index('id="settings-model"')]
    assert "settings-server-aliases" in server
    assert "settings.server.auto_start_on_launch" in server


def test_mirror_modal_edits_the_modelscope_endpoint_too():
    modal = DASHBOARD[DASHBOARD.index('aria-labelledby="hf-mirror-modal-title"') :]
    modal = modal[: modal.index("</dialog>")]
    assert 'x-model="hfMirrorEndpoint"' in modal
    assert 'x-model="msMirrorEndpoint"' in modal
    assert "t('settings.modelscope.endpoint')" in modal


def test_bench_warmup_options_send_server_values():
    select = BENCH[BENCH.index('x-model="benchWarmupMode"') :]
    select = select[: select.index("</select>")]
    values = re.findall(r'<option value="([a-z0-9_]+)"', select)
    assert values == [mode.value for mode in BenchmarkWarmupMode]
    assert ':disabled="benchRunning"' in select


def test_new_keys_are_translated_in_english_and_vietnamese():
    en = json.loads((ROOT / "i18n/en.json").read_text())
    vi = json.loads((ROOT / "i18n/vi.json").read_text())
    for key in NEW_KEYS:
        assert en.get(key), key
        assert vi.get(key), key
    for key in NEW_KEYS:
        if key.startswith("bench.config.warmup.") or key.endswith("_mode"):
            continue
        assert vi[key] != en[key], key
    assert en["settings.huggingface.endpoint"] != en["settings.modelscope.endpoint"]


def test_save_sends_aliases_and_auto_start_when_supervised():
    out = _save_payload(supervised=True)
    assert out["error"] == ""
    assert out["loaded"]["server"]["server_aliases"] == ["wardex.local"]
    assert out["loaded"]["modelscope"]["endpoint"] == "https://ms-mirror.example"
    body = out["body"]
    assert body["server_aliases"] == ["wardex.local", "10.0.0.5", "box.lan"]
    assert body["auto_start_on_launch"] is False
    assert out["refreshedServerInfo"] is True


def test_save_leaves_auto_start_alone_without_the_desktop_app():
    body = _save_payload(supervised=False)["body"]
    assert "auto_start_on_launch" not in body
    assert body["server_aliases"] == ["wardex.local", "10.0.0.5", "box.lan"]


def test_reset_to_defaults_keeps_the_supervised_flag():
    out = _run(
        f"responses['/admin/api/global-settings'] = {_settings_response(True)};\n"
        + r"""
(async () => {
    const state = dashboard();
    await state.loadGlobalSettings();
    const defaults = JSON.parse(JSON.stringify(state.globalSettings));
    defaults.server.supervised = false;
    defaults.server.server_aliases = [];
    defaults.server.auto_start_on_launch = true;
    defaults.ui = {language: 'en'};
    responses['/admin/api/global-settings/defaults'] = defaults;
    await state.resetGlobalSettingsDefaults();
    console.log(JSON.stringify(state.globalSettings.server));
})().catch(e => console.log(String((e && e.stack) || e)));
"""
    )
    assert out["supervised"] is True
    assert out["server_aliases"] == []
    assert out["auto_start_on_launch"] is True


def test_mirror_save_sends_both_endpoints():
    out = _run(
        r"""
(async () => {
    const state = dashboard();
    state.openHfMirrorModal();
    state.hfMirrorEndpoint = ' https://hf-mirror.com ';
    state.msMirrorEndpoint = 'https://ms-mirror.example';
    await state.saveHfMirrorEndpoint();
    console.log(JSON.stringify({
        body: requests[0].body,
        hf: state.globalSettings.huggingface.endpoint,
        ms: state.globalSettings.modelscope.endpoint,
        open: state.showHfMirrorModal,
    }));
})().catch(e => console.log(String((e && e.stack) || e)));
"""
    )
    assert out["body"] == {
        "hf_endpoint": "https://hf-mirror.com",
        "ms_endpoint": "https://ms-mirror.example",
    }
    assert out["hf"] == "https://hf-mirror.com"
    assert out["ms"] == "https://ms-mirror.example"
    assert out["open"] is False


def test_bench_start_sends_and_restores_the_warmup_mode():
    out = _run(
        r"""
responses['/admin/api/bench/start'] = {bench_id: 'b1'};
(async () => {
    const state = dashboard();
    state.benchModelId = 'm';
    state.benchDeviceInfo = {};
    state.connectBenchSSE = () => {};
    const initial = state.benchWarmupMode;
    state.benchWarmupMode = 'ane_2048';
    await state.startBenchmark();
    const sent = requests.find(r => r.url === '/admin/api/bench/start').body.warmup_mode;
    state._restoreBenchRunSource({model_id: 'm', context_profile: 'code_python'});
    const fallback = state.benchWarmupMode;
    state._restoreBenchRunSource({model_id: 'm', warmup_mode: 'ane_2048'});
    console.log(JSON.stringify({initial, sent, fallback, restored: state.benchWarmupMode}));
})().catch(e => console.log(String((e && e.stack) || e)));
"""
    )
    assert out == {
        "initial": "quick",
        "sent": "ane_2048",
        "fallback": "quick",
        "restored": "ane_2048",
    }
