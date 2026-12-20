# SPDX-License-Identifier: Apache-2.0
"""Usage history dashboard rendering and its i18n keys."""

import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from wardex_web import routes as webui

from wardex.admin.auth import require_admin
from wardex.admin.routes import router
from wardex.server_metrics import ServerMetrics
from wardex.usage_history import UsageHistory

ROOT = Path(__file__).resolve().parents[1]
I18N_DIR = ROOT / "wardex_web/i18n"
USAGE_HISTORY_I18N_KEYS = {
    "settings.usage.section_label",
    "settings.usage.history",
    "settings.usage.history_hint",
    "usage.disabled",
    "usage.open_settings",
}


@pytest.fixture
def client(tmp_path, monkeypatch):
    metrics = ServerMetrics()
    metrics.usage_history = UsageHistory(tmp_path / "usage.sqlite3")
    metrics.record_request_complete(100, 20, 60, 0.5, 1.0, "canonical-model", 2.0)
    metrics.usage_history.flush()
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
    app = FastAPI()
    app.include_router(webui.router)
    app.include_router(router)
    app.dependency_overrides[require_admin] = lambda: True
    app.dependency_overrides[webui.require_admin] = lambda: True
    with (
        patch("wardex.server_metrics.get_server_metrics", return_value=metrics),
        TestClient(app) as client,
    ):
        yield client, metrics
    metrics.close()


def test_usage_template_renders_with_localized_labels(client):
    client, _ = client
    response = client.get("/admin/dashboard")
    assert response.status_code == 200
    assert 'x-data="usageHistory()"' in response.text
    assert "Usage History" in response.text
    assert "js/usage.js" in response.text
    assert (
        'id="usage-heading" class="text-xl font-bold">Usage History</h3>'
        in response.text
    )


def test_dashboard_renders_usage_history_switch_and_disabled_notice(client):
    client, _ = client
    html = client.get("/admin/dashboard").text
    assert "globalSettings.usage.usage_history" in html
    assert "Record usage history" in html
    assert "Usage history is off. Turn it on in Settings" in html
    assert "setSettingsTab('global')" in html
    javascript = (ROOT / "wardex_web/static/js/dashboard.js").read_text(encoding="utf-8")
    assert "usage: { usage_history: true }" in javascript
    assert "usage_history: this.globalSettings.usage.usage_history" in javascript


def test_usage_history_i18n_keys_present_in_every_locale():
    locales = sorted(I18N_DIR.glob("*.json"))
    assert [path.stem for path in locales] == ["en", "vi"]
    for locale_path in locales:
        locale = json.loads(locale_path.read_text(encoding="utf-8"))
        missing = {key for key in USAGE_HISTORY_I18N_KEYS if not locale.get(key)}
        assert not missing, f"{locale_path.name}: missing {sorted(missing)}"


def test_dashboard_counts_follow_the_ui_language():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for dashboard behavior tests")
    script = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const countSource = fs.readFileSync('wardex_web/static/js/count_format.js', 'utf8');
const source = fs.readFileSync('wardex_web/static/js/dashboard.js', 'utf8');
const render = (lang, fn, value) => {
    const context = {localStorage: {getItem: () => null}, window: {t: key => key},
                     document: {documentElement: {lang}}};
    return vm.runInNewContext(countSource + '\n' + source + '\n dashboard;', context)()[fn](value);
};
const exact = (lang, value) => {
    const context = {window: {}, document: {documentElement: {lang}}};
    vm.runInNewContext(countSource, context);
    return context.window.wardexCount.exact(value, lang);
};
// Only English and Vietnamese ship: both use the same compact units and
// keep their own digit grouping.
assert.equal(render('en', 'formatNumber', 12345678), '12.3M');
assert.equal(render('vi', 'formatNumber', 12345678), '12.3M');
assert.equal(render('vi', 'formatTokenCount', 19290), '19.3k');
assert.equal(render('vi', 'formatDownloads', 123456789), '123.5M');
assert.equal(exact('en', 1234567), '1,234,567');
assert.equal(exact('vi', 1234567), '1.234.567');
assert.equal(countSource.includes('eastAsian'), false);
assert.equal(source.includes('eastAsian'), false);
"""
    result = subprocess.run(
        [node, "-e", script], cwd=ROOT, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout + result.stderr
