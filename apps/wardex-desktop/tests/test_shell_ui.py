# SPDX-License-Identifier: Apache-2.0
"""The desktop shell's own pages (apps/wardex-desktop/ui) and the files the
Rust side shares with them.

The shell has two kinds of text: menus and dialogs built in Rust, and the
setup and status pages. Both read ui/i18n/<lang>.json, so a key missing from
that file shows up as a raw key on screen. These tests catch that without
building the app.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

DESKTOP = Path(__file__).resolve().parents[1]
REPO = DESKTOP.parents[1]
UI = DESKTOP / "ui"
SHELL_JS = UI / "shell.js"
INDEX_HTML = UI / "index.html"
LANGS = ("en", "vi")
STATES = ("stopped", "starting", "running", "stopping", "unresponsive", "failed")

JSC = Path(
    "/System/Library/Frameworks/JavaScriptCore.framework/Versions/Current/Helpers/jsc"
)


def _strings(lang: str) -> dict:
    return json.loads((UI / "i18n" / f"{lang}.json").read_text(encoding="utf-8"))


def _placeholders(text: str) -> set:
    return set(re.findall(r"\{(\w+)\}", text))


# ------------------------------------------------------------ translations


def test_only_english_and_vietnamese():
    assert sorted(p.stem for p in (UI / "i18n").glob("*.json")) == sorted(LANGS)


def test_both_languages_have_the_same_keys_and_placeholders():
    en, vi = _strings("en"), _strings("vi")
    assert set(en) == set(vi)
    for key in en:
        assert en[key].strip() and vi[key].strip(), key
        assert _placeholders(en[key]) == _placeholders(vi[key]), key


def test_every_state_has_its_texts():
    en = _strings("en")
    for state in STATES:
        assert f"tray.status.{state}" in en
        assert f"status.title.{state}" in en
    assert "{port}" in en["tray.status.running"]


def test_keys_used_by_the_page_exist():
    en = _strings("en")
    html = INDEX_HTML.read_text(encoding="utf-8")
    js = SHELL_JS.read_text(encoding="utf-8")
    used = set(re.findall(r'data-i18n="([^"]+)"', html))
    used |= set(re.findall(r"\bt\(\s*'([a-z_.]+)'", js))
    # Keys chosen at run time: t(cond ? 'a' : 'b').
    used |= {k for k in re.findall(r"'((?:welcome|status|error)\.[a-z_.]+)'", js)}
    used = {k for k in used if not k.endswith(".")}
    assert len(used) > 30
    assert sorted(used - set(en)) == []


def test_keys_used_by_the_rust_side_exist():
    en = _strings("en")
    source = "\n".join(
        p.read_text(encoding="utf-8") for p in (DESKTOP / "src").glob("*.rs")
    )
    # Every quoted string shaped like a key of one of the shell's groups.
    groups = "tray|menu|about|dialog|notice|pause|cli|status|welcome|error"
    used = set(re.findall(rf'"((?:{groups})\.[a-z_.]+[a-z_])"', source))
    assert len(used) > 30
    assert sorted(used - set(en)) == []


def test_no_key_is_left_unused():
    en = _strings("en")
    haystack = "\n".join(
        p.read_text(encoding="utf-8")
        for p in [INDEX_HTML, SHELL_JS, *(DESKTOP / "src").glob("*.rs")]
    )
    built_at_run_time = ("tray.status.", "status.title.", "status.body.")
    unused = [
        key
        for key in en
        if key not in haystack and not key.startswith(built_at_run_time)
    ]
    assert unused == []


# -------------------------------------------------------------- the page


def test_every_element_the_script_looks_up_is_in_the_page():
    html = INDEX_HTML.read_text(encoding="utf-8")
    js = SHELL_JS.read_text(encoding="utf-8")
    ids = set(re.findall(r'\bid="([^"]+)"', html))
    wanted = set(re.findall(r"\$\('([^']+)'\)", js))
    wanted |= set(re.findall(r"getElementById\('([^']+)'\)", js))
    assert len(wanted) > 15
    assert sorted(wanted - ids) == []


def test_the_page_loads_nothing_from_outside():
    """The page is compiled into the app and runs under a strict CSP."""
    html = INDEX_HTML.read_text(encoding="utf-8")
    assert not re.search(r'(src|href)="(https?:)?//', html)
    assert "<script>" not in html and "onclick=" not in html
    conf = json.loads((DESKTOP / "tauri.conf.json").read_text(encoding="utf-8"))
    csp = conf["app"]["security"]["csp"]
    assert "default-src 'self'" in csp
    assert "unsafe-eval" not in csp
    assert "script-src" not in csp  # falls back to default-src 'self'


def test_only_the_shells_own_pages_may_call_commands():
    cap = json.loads(
        (DESKTOP / "capabilities" / "default.json").read_text(encoding="utf-8")
    )
    # No `remote` entry: the dashboard, an http page, gets no commands.
    assert cap.get("local", True) is True
    assert "remote" not in cap
    assert cap["windows"] == ["main"]


def _run(script: str):
    """Run `script` with the page's helpers as `S`; its one print is the result."""
    node = shutil.which("node")
    if node is not None:
        prelude = f"const S = require({json.dumps(str(SHELL_JS))});\nconst print = console.log;\n"
        command = [node, "-e", prelude + script]
    elif JSC.exists():
        prelude = f"load({json.dumps(str(SHELL_JS))});\nconst S = globalThis.WardexShell;\n"
        command = [str(JSC), "-e", prelude + script]
    else:
        pytest.skip("Node.js or JavaScriptCore is required for the shell UI tests")
    result = subprocess.run(command, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    try:
        return json.loads(result.stdout)
    except ValueError:
        pytest.fail(result.stdout + result.stderr)


def _state_js(server: dict, **extra) -> str:
    state = {
        "view": "status",
        "setup_done": False,
        "server": {"state": "stopped", "message": None, "port": 8000, **server},
        "conflict": None,
        "log_tail": None,
        **extra,
    }
    return json.dumps(state)


def test_format_and_translator():
    out = _run(r"""
const t = S.translator({'a.b': 'Port {port} of {host}', 'plain': 'Plain'});
print(JSON.stringify({
    filled: t('a.b', {port: 8000, host: 'here'}),
    partly: t('a.b', {port: 0}),
    missing: t('no.such.key'),
    plain: t('plain'),
    noStrings: S.translator(null)('x.y'),
}));
""")
    assert out == {
        "filled": "Port 8000 of here",
        "partly": "Port 0 of {host}",
        "missing": "no.such.key",
        "plain": "Plain",
        "noStrings": "x.y",
    }


def test_status_buttons_follow_the_server_state():
    states = {name: _state_js({"state": name}) for name in STATES}
    out = _run(
        "const t = S.translator({});\nconst out = {};\n"
        + "\n".join(
            f"out[{json.dumps(name)}] = S.statusModel({js}, t);"
            for name, js in states.items()
        )
        + "\nprint(JSON.stringify(out));"
    )

    def buttons(name):
        m = out[name]
        return {
            k
            for k in ("showStart", "showForce", "showStop", "showOpenDashboard")
            if m[k]
        }

    assert buttons("stopped") == {"showStart"}
    assert buttons("starting") == {"showStop"}
    assert buttons("stopping") == set()
    assert buttons("running") == {"showOpenDashboard"}
    assert buttons("unresponsive") == {"showForce", "showStop"}
    assert buttons("failed") == {"showStart", "showForce"}
    for name in STATES:
        assert out[name]["title"] == f"status.title.{name}"
        assert out[name]["showLog"] is (name in ("failed", "unresponsive"))
        assert out[name]["showPortForm"] is False


def test_a_port_conflict_offers_another_port():
    en = json.dumps(_strings("en"))
    out = _run(f"""
const t = S.translator({en});
const failed = (extra) => Object.assign({{view: 'status', server: {{state: 'failed', message: 'Port 8000 in use', port: 8000}}, conflict: null, log_tail: ''}}, extra);
print(JSON.stringify({{
    wardex: S.statusModel(failed({{conflict: {{pid: 77, is_wardex: true}}}}), t),
    other: S.statusModel(failed({{conflict: {{pid: null, is_wardex: false}}}}), t),
    // A conflict left over from an earlier failure is not shown once running.
    stale: S.statusModel({{view: 'status', server: {{state: 'running', port: 8000}}, conflict: {{pid: 77, is_wardex: true}}}}, t),
    badPort: S.statusModel(failed({{server: {{state: 'failed', message: 'Port must be a number between 1 and 65535.', port: 8000}}}}), t),
    crash: S.statusModel(failed({{server: {{state: 'failed', message: 'Server exited (code 1). Auto-restart failed after 3 attempts.', port: 8000}}, log_tail: 'line one\\nline two'}}), t),
    denied: S.statusModel(failed({{server: {{state: 'failed', message: 'Server exited (code 1)', port: 8000}}, log_tail: "PermissionError: [Errno 1] Operation not permitted: '/Volumes/X'"}}), t),
}}));
""")
    assert out["wardex"]["showPortForm"] is True
    assert "8000" in out["wardex"]["message"] and "77" in out["wardex"]["message"]
    assert "Wardex" in out["wardex"]["message"]
    assert out["other"]["showPortForm"] is True
    assert "{" not in out["other"]["message"]
    assert out["other"]["message"] != out["wardex"]["message"]
    assert out["stale"]["showPortForm"] is False and out["stale"]["message"] == ""
    assert out["badPort"]["showPortForm"] is True
    assert out["crash"]["showPortForm"] is False
    assert out["crash"]["message"].startswith("Server exited")
    assert out["crash"]["logText"] == "line one\nline two"
    assert out["crash"]["showAccessHint"] is False
    assert out["denied"]["showAccessHint"] is True
    # An empty log says so instead of showing an empty box.
    assert out["wardex"]["logText"] == _strings("en")["status.log.empty"]


def test_setup_steps():
    out = _run(r"""
print(JSON.stringify({
    fresh: S.welcomeStep({setup_done: false}, 'intro'),
    onForm: S.welcomeStep({setup_done: false}, 'setup'),
    done: S.welcomeStep({setup_done: true}, 'setup'),
    doneFromIntro: S.welcomeStep({setup_done: true}, 'intro'),
    odd: S.welcomeStep({setup_done: false}, 'complete'),
}));
""")
    assert out == {
        "fresh": "intro",
        "onForm": "setup",
        "done": "complete",
        "doneFromIntro": "complete",
        "odd": "intro",
    }


# ------------------------------------------------------------- packaging


def test_one_version_everywhere():
    version = re.search(
        r'__version__\s*=\s*"([^"]+)"',
        (REPO / "wardex" / "_version.py").read_text(encoding="utf-8"),
    ).group(1)
    cargo = re.search(
        r'^version\s*=\s*"([^"]+)"',
        (DESKTOP / "Cargo.toml").read_text(encoding="utf-8"),
        re.M,
    ).group(1)
    conf = json.loads((DESKTOP / "tauri.conf.json").read_text(encoding="utf-8"))
    # Cargo wants semver (1.0.0-rc1), Python wants PEP 440 (1.0.0rc1).
    assert cargo.replace("-", "") == version
    assert conf["version"] == cargo


def test_info_plist_template():
    import plistlib

    text = (DESKTOP / "macos" / "Info.plist").read_text(encoding="utf-8")
    filled = (
        text.replace("@VERSION@", "1.2.3")
        .replace("@BUILD@", "45")
        .replace("@MIN_MACOS@", "15.0")
    )
    assert "@" not in re.sub(r"<!--.*?-->", "", filled, flags=re.S)
    plist = plistlib.loads(filled.encode("utf-8"))
    assert plist["CFBundleIdentifier"] == "app.wardex"
    assert plist["CFBundleExecutable"] == "Wardex"
    assert plist["CFBundleShortVersionString"] == "1.2.3"
    assert plist["CFBundleLocalizations"] == ["en", "vi"]
    # Starting as a UI element makes macOS 26 refuse the menu bar icon.
    assert "LSUIElement" not in plist
    # macOS must not end an app that has no window but runs a server.
    assert plist["NSSupportsAutomaticTermination"] is False
    assert plist["NSAppTransportSecurity"] == {"NSAllowsLocalNetworking": True}


def test_kernel_build_checks_for_the_metal_compiler_before_deleting():
    """The kernel build starts by deleting the built kernels. Without the
    Metal compiler they cannot be rebuilt, so the check must come first."""
    script = (DESKTOP / "scripts" / "build.sh").read_text(encoding="utf-8")
    body = script[script.index("_build_custom_kernels() {") :]
    body = body[: body.index("\n}\n")]
    assert body.index("_require_metal_compiler") < body.index(
        "_clean_custom_kernel_build_artifacts"
    )
    # And once at the top, before cargo or any staging work.
    early = script.index('if [ "$WITH_CUSTOM_KERNEL" = "1" ] && [ "$BARE" -eq 0 ]; then')
    assert early < script.index("# --- cargo")
    assert "MetalToolchain" in script


def test_make_app_builds_the_desktop_shell():
    makefile = (REPO / "Makefile").read_text(encoding="utf-8")
    assert "apps/wardex-desktop/scripts/build.sh release --with-custom-kernel" in makefile


def test_tray_icons_are_template_images():
    """Black with alpha only, so macOS can recolour them for the menu bar."""
    Image = pytest.importorskip("PIL.Image")
    for name in ("tray-outline.png", "tray-filled.png"):
        image = Image.open(DESKTOP / "icons" / name)
        assert image.mode == "RGBA" and image.size[0] == image.size[1], name
        red, green, blue, alpha = image.split()
        assert red.getextrema() == green.getextrema() == blue.getextrema() == (0, 0)
        assert alpha.getextrema() == (0, 255), name


def _script(name: str) -> str:
    return (DESKTOP / "scripts" / name).read_text(encoding="utf-8")


def test_signing_covers_the_kernels_and_hardens_release_builds():
    """Notarization rejects an app with any unsigned or ad-hoc native file.
    The custom kernels sit in Resources/wardex, outside Resources/Python."""
    script = _script("build.sh")
    assert '_sign_embedded_mach_o_files "$RESOURCES_DIR"' in script
    assert "--options runtime --timestamp" in script
    embedded = script.index('_sign_embedded_mach_o_files "$RESOURCES_DIR"')
    assert embedded < script.index('_codesign "$STAGED_APP"')


def test_release_dmgs_check_the_oldest_macos_they_claim():
    script = _script("make_dmg.sh")
    assert "swap_platform_wheels" in script
    assert script.index('_check_minimum_macos "$app"') < script.index("hdiutil create")


def test_minimum_macos_ignores_the_linker_version():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "check_minimum_macos", DESKTOP / "scripts" / "check_minimum_macos.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    build_version = """a.so:
Load command 8
      cmd LC_BUILD_VERSION
  cmdsize 32
 platform MACOS
    minos 26.2
      sdk 26.5
   ntools 1
     tool LD
  version 1267.0
"""
    version_min = """b.so:
Load command 8
      cmd LC_VERSION_MIN_MACOSX
  cmdsize 16
  version 11.0
      sdk 11.3
"""
    assert module.parse_build_info(build_version) == "26.2"
    assert module.parse_build_info(version_min) == "11.0"
    assert module.parse_build_info("c.o: no load commands") is None
