# SPDX-License-Identifier: Apache-2.0
"""Tests for the ANEMLL Forge external engine, against a fake Forge checkout.

The fake ``forge.py`` below stands in for ``forge.py serve``: it binds its
port only once "loaded" (as Forge does), answers /health and
/v1/chat/completions in Forge's response shapes (reasoning_content, tool
calls streamed name first, a usage chunk), and can announce a first-start
ANE compile or fail at startup. It deliberately runs requests concurrently,
so the engine's own serialization is what the tests observe.
"""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

from wardex.engine import anemll_forge as forge_mod
from wardex.engine.anemll_forge import (
    STARTUP_PRELOAD,
    AnemllForgeEngine,
    ForgeNotCompiledError,
    chip_problem,
    choose_ctx,
    find_forge_install,
    forge_template_kwargs,
    parse_ctx,
    resolve_forge_launch,
)
from wardex.engine_pool import EngineEntry, EnginePool
from wardex.exceptions import (
    InvalidRequestError,
    ModelLoadingError,
    ModelUnavailableError,
)
from wardex.forge_bundle import read_bundle
from wardex.model_discovery import discover_models
from wardex.settings import GlobalSettings, IntegrationSettings

GIB = 1024**3
CTXS_192K = [8192, 16384, 32768, 65536, 98304, 131072, 196608]
CTXS_64K = [8192, 16384, 32768, 49152, 65536]

FAKE_FORGE = textwrap.dedent("""\
    import json, os, sys, threading, time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from pathlib import Path

    ROOT = Path(__file__).resolve().parent
    args = sys.argv[1:]
    (ROOT / "argv.json").write_text(json.dumps(args))
    mode = os.environ.get("FAKE_FORGE_MODE", "ok")
    def opt(name):
        return args[args.index(name) + 1] if name in args else None
    if args[0] != "serve":
        print("forge.py: error: unexpected command", flush=True); sys.exit(2)
    if mode == "crash":
        print("loading target ...", flush=True)
        print("usage: forge.py [-h]", flush=True)
        print("forge.py serve: error: Missing build manifest: /x/manifest.json", flush=True)
        sys.exit(2)
    if mode in ("compile", "compile_then_serve"):
        print("[ANE compile] 16 of 18 packages are not compiled yet for this Mac "
              "(macOS 27A1, Python 'python'): compiling them once now", flush=True)
        if mode == "compile":
            while True:
                time.sleep(0.1)
        time.sleep(0.5)
        print("[ANE compile] done in 0s: 18 packages compiled", flush=True)
    delay = float(os.environ.get("FAKE_FORGE_DELAY", "0"))
    state = {"active": 0, "max_active": 0}
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, *a):
            pass
        def _json(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def do_GET(self):
            if self.path == "/health":
                self._json(200, {"status": "ok", "model": "qwen38-27b-ane",
                                 "context": int(opt("--ctx")), "position": 0,
                                 "max_active": state["max_active"],
                                 "decode_live": None})
            else:
                self._json(404, {"error": {"message": "not found"}})
        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            (ROOT / "last_request.json").write_text(json.dumps(req))
            text = req["messages"][-1]["content"]
            if "TOO_LONG" in text:
                return self._json(400, {"error": {"message": "prompt is 99999 tokens; context is 16384",
                                                  "code": "context_length_exceeded"}})
            with lock:
                state["active"] += 1
                state["max_active"] = max(state["max_active"], state["active"])
                (ROOT / "max_active").write_text(str(state["max_active"]))
            try:
                time.sleep(delay)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                def emit(delta, finish=None, usage=None):
                    chunk = {"object": "chat.completion.chunk", "model": "qwen38-27b-ane",
                             "choices": [] if usage else [{"index": 0, "delta": delta,
                                                            "finish_reason": finish}]}
                    if usage:
                        chunk["usage"] = usage
                    self.wfile.write(f"data: {json.dumps(chunk)}\\n\\n".encode())
                    self.wfile.flush()
                emit({"role": "assistant", "content": ""})
                kw = req.get("chat_template_kwargs") or {}
                if kw.get("enable_thinking"):
                    emit({"reasoning_content": "Let me think."})
                    emit({"reasoning_content": " Done."})
                finish = "stop"
                if req.get("tools"):
                    emit({"tool_calls": [{"index": 0, "id": "call_abc", "type": "function",
                                          "function": {"name": "get_weather", "arguments": ""}}]})
                    emit({"tool_calls": [{"index": 0, "function": {"arguments": '{"city": '}}]})
                    emit({"tool_calls": [{"index": 0, "function": {"arguments": '"Paris"}'}}]})
                    finish = "tool_calls"
                else:
                    emit({"content": "Hello"})
                    emit({"content": " world"})
                emit({}, finish=finish)
                if (req.get("stream_options") or {}).get("include_usage"):
                    emit({}, usage={"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17,
                                    "prompt_tokens_details": {"cached_tokens": 4}})
                self.wfile.write(b"data: [DONE]\\n\\n")
                self.wfile.flush()
            finally:
                with lock:
                    state["active"] -= 1

    host, port = opt("--host"), int(opt("--port"))
    print("[ANE compile] all 18 packages already compiled for this Mac: loading from cache", flush=True)
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"[qwen38-27b-ane] serving OpenAI API on http://{host}:{port}/v1", flush=True)
    server.serve_forever()
""")


# -- fixtures -------------------------------------------------------------------------


def _write_build(path: Path, ctxs: list[int], *, fp8: bool, m5: bool) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    chunks = []
    for i in range(0, 64, 4):
        name = f"chunk_L{i:02d}-{i + 3:02d}.aimodel"
        (path / name).mkdir()
        (path / name / "main.hash").write_bytes(b"\x01" * 8)
        chunk = {
            "file": name,
            "entries": [f"v8_{c // 1024}k" for c in ctxs],
            "numerics": {"ATT_INT8MM": "s8,s8b,sm8,pvf8" if fp8 else "s8,s8b"},
        }
        if m5:
            chunk["entries_by_soc"] = {"m5": {f"v8_{c // 1024}k_m5": [] for c in ctxs}}
        chunks.append(chunk)
    (path / "head_T8.aimodel").mkdir()
    manifest = {
        "version": "coreai1",
        "T": 8,
        "ctxs": ctxs,
        "chunks": chunks,
        "head": {"file": "head_T8.aimodel"},
        "kv_cache": {"format": "kv8"},
    }
    (path / "manifest.json").write_text(json.dumps(manifest))
    return path


def _write_bundle(root: Path, kind: str = "192k") -> Path:
    model = root / "model"
    model.mkdir(parents=True)
    config = {
        "model_type": "qwen3_5",
        "architectures": ["Qwen3_5ForConditionalGeneration"],
        "text_config": {"num_hidden_layers": 64, "hidden_size": 5120},
    }
    (model / "config.json").write_text(json.dumps(config))
    (root / "config.json").write_text(json.dumps(config))
    (model / "tokenizer.json").write_text("{}")
    (model / "embed_tokens_fp16.npy").write_bytes(b"\0" * 1024)
    if kind == "192k":
        _write_build(root / "coreai" / "m6-192k", CTXS_192K, fp8=True, m5=False)
        for name in ("all3", "gu2a3"):
            pkg = root / "drafter" / name / "dflash2_lut4_gptq_nohead.aimodel"
            pkg.mkdir(parents=True)
            (pkg.parent / "config.json").write_text("{}")
    else:
        _write_build(root / "coreai", CTXS_64K, fp8=True, m5=True)
        (root / "drafter" / "dflash2_lut4_gptq.aimodel").mkdir(parents=True)
    return root


def _write_checkout(root: Path) -> Path:
    root.mkdir(parents=True)
    (root / "forge.py").write_text(FAKE_FORGE)
    python = root / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    python.chmod(0o755)
    bridge = root / "coreai" / "swift_bridge" / "libcoreai_bridge.dylib"
    bridge.parent.mkdir(parents=True)
    bridge.write_bytes(b"")
    return root


@pytest.fixture
def chip(monkeypatch):
    """Pretend to be a chip of the given M generation."""

    def set_chip(generation: int | None, name: str | None = None):
        monkeypatch.setattr(
            forge_mod,
            "chip_generation",
            lambda: (generation, name or f"Apple M{generation} Max"),
        )

    monkeypatch.delenv(forge_mod.ENV_SKIP_CHIP_CHECK, raising=False)
    monkeypatch.delenv(forge_mod.ENV_FORGE_PATH, raising=False)
    monkeypatch.delenv(forge_mod.ENV_FORGE_PYTHON, raising=False)
    set_chip(6)
    return set_chip


@pytest.fixture
def setup(tmp_path, chip):
    bundle = _write_bundle(tmp_path / "models" / "anemll-forge-qwen3.8-27B-192K")
    checkout = _write_checkout(tmp_path / "anemll-forge")
    integrations = IntegrationSettings(anemll_forge_path=str(checkout))
    return SimpleNamespace(bundle=bundle, checkout=checkout, integrations=integrations)


@pytest.fixture
def no_tokenizer(monkeypatch):
    monkeypatch.setattr(
        AnemllForgeEngine,
        "_load_tokenizer",
        lambda self: setattr(self, "_tokenizer", MagicMock()),
    )
    monkeypatch.setattr(forge_mod, "STARTUP_POLL_SECONDS", 0.05)


def _engine(setup, tmp_path, **changes) -> AnemllForgeEngine:
    for key, value in changes.items():
        setattr(setup.integrations, key, value)
    launch, reason = resolve_forge_launch(setup.bundle, setup.integrations)
    assert launch is not None, reason
    return AnemllForgeEngine("anemll-forge-qwen3.8-27B-192K", launch, tmp_path / "logs")


# -- bundles and discovery ------------------------------------------------------------


class TestBundle:
    def test_192k_build_needs_an_m6(self, tmp_path):
        bundle = read_bundle(_write_bundle(tmp_path / "b"))
        assert [b.path.name for b in bundle.builds] == ["m6-192k"]
        assert bundle.builds[0].needs_m6 is True
        assert bundle.max_context == 196608
        assert [d.parent.name for d in bundle.drafters] == ["all3", "gu2a3"]

    def test_64k_dual_build_runs_on_m5(self, tmp_path):
        bundle = read_bundle(_write_bundle(tmp_path / "b", kind="64k"))
        assert bundle.builds[0].path.name == "coreai"
        assert bundle.builds[0].needs_m6 is False
        assert bundle.max_context == 65536

    def test_incomplete_bundle_is_not_one(self, tmp_path):
        root = _write_bundle(tmp_path / "b")
        shutil.rmtree(root / "coreai" / "m6-192k" / "chunk_L60-63.aimodel")
        assert read_bundle(root) is None
        assert read_bundle(tmp_path) is None

    def test_discovery_registers_a_forge_model(self, tmp_path):
        _write_bundle(tmp_path / "models" / "anemll" / "anemll-forge-qwen3.8-27B-192K")
        _write_bundle(tmp_path / "models" / "forge-64k", kind="64k")
        models = discover_models(tmp_path / "models")

        forge = models["anemll-forge-qwen3.8-27B-192K"]
        assert forge.model_format == "anemll_forge"
        assert forge.engine_type == "batched"
        assert forge.model_type == "llm"
        assert forge.model_context_length == 196608
        assert forge.thinking_default is False
        assert forge.config_model_type == "qwen3_5"
        assert forge.estimated_size > 0
        assert models["forge-64k"].model_context_length == 65536

    def test_discovery_of_a_bundle_folder_itself(self, tmp_path):
        root = _write_bundle(tmp_path / "anemll-forge-qwen3.8-27B-192K")
        models = discover_models(root)
        assert list(models) == ["anemll-forge-qwen3.8-27B-192K"]


# -- configuration --------------------------------------------------------------------


class TestConfiguration:
    def test_ctx_choice(self, tmp_path):
        build = read_bundle(_write_bundle(tmp_path / "b")).builds[0]
        assert choose_ctx(build, None) == 16384
        assert choose_ctx(build, 100_000) == 98304
        assert choose_ctx(build, 1_000_000) == 196608
        assert choose_ctx(build, 1000) == 8192
        assert parse_ctx("64K") == 65536
        assert parse_ctx("16384") == 16384
        assert parse_ctx("x") is None

    def test_launch_defaults_and_commands(self, setup):
        launch, reason = resolve_forge_launch(setup.bundle, setup.integrations)
        assert reason == ""
        assert launch.ctx == 16384
        assert launch.draft.parent.name == "all3"
        serve = launch.serve_command(9999)
        assert serve[:4] == [
            str(setup.checkout / ".venv" / "bin" / "python"),
            "-u",
            str(setup.checkout / "forge.py"),
            "serve",
        ]
        assert serve[serve.index("--build") + 1] == str(
            setup.bundle / "coreai" / "m6-192k"
        )
        assert serve[serve.index("--model") + 1] == str(setup.bundle / "model")
        assert serve[serve.index("--ctx") + 1] == "16384"
        assert serve[serve.index("--host") + 1] == "127.0.0.1"
        assert serve[serve.index("--drafter") + 1] == str(launch.draft.parent)
        compile_ = launch.compile_command()
        assert compile_[2:] == [
            "compile",
            "--build",
            str(setup.bundle / "coreai" / "m6-192k"),
            "--ctx",
            "16K",
            "--draft",
            str(launch.draft),
        ]
        assert launch.compile_hint().startswith(f"cd {setup.checkout} && ")

    def test_model_context_window_and_global_ctx(self, setup):
        setup.integrations.anemll_forge_ctx = 65536
        launch, _ = resolve_forge_launch(setup.bundle, setup.integrations)
        assert launch.ctx == 65536
        launch, _ = resolve_forge_launch(setup.bundle, setup.integrations, 140_000)
        assert launch.ctx == 131072
        # The full build compiles without a --ctx cap.
        launch, _ = resolve_forge_launch(setup.bundle, setup.integrations, 196608)
        assert "--ctx" not in launch.compile_command()

    def test_drafter_choices(self, setup):
        setup.integrations.anemll_forge_drafter = "off"
        launch, _ = resolve_forge_launch(setup.bundle, setup.integrations)
        assert launch.draft is None
        assert "--plain" in launch.serve_command(1)
        assert "--draft" not in launch.compile_command()
        setup.integrations.anemll_forge_drafter = "gu2a3"
        launch, _ = resolve_forge_launch(setup.bundle, setup.integrations)
        assert launch.draft.parent.name == "gu2a3"
        setup.integrations.anemll_forge_drafter = "nope"
        launch, reason = resolve_forge_launch(setup.bundle, setup.integrations)
        assert launch is None
        assert "all3, gu2a3" in reason

    def test_install_problems(self, setup, monkeypatch):
        install, reason = find_forge_install(str(setup.checkout / "missing"))
        assert install is None and "forge.py is missing" in reason
        (setup.checkout / "coreai/swift_bridge/libcoreai_bridge.dylib").unlink()
        install, reason = find_forge_install(str(setup.checkout))
        assert install is None and "coreai/swift_bridge/build.sh" in reason
        install, reason = find_forge_install(str(setup.checkout), "/no/python")
        assert install is None and "requirements-inference.txt" in reason
        monkeypatch.setenv(forge_mod.ENV_FORGE_PATH, str(setup.checkout))
        install, reason = find_forge_install(None)
        assert "build.sh" in reason  # the environment names the checkout

    def test_settings_round_trip(self):
        integrations = IntegrationSettings(
            anemll_forge_path="/x",
            anemll_forge_ctx=65536,
            anemll_forge_drafter="gu2a3",
            anemll_forge_port=8765,
            anemll_forge_allow_compile=True,
        )
        restored = IntegrationSettings.from_dict(integrations.to_dict())
        assert restored == integrations
        assert IntegrationSettings.from_dict({}).anemll_forge_drafter == "auto"
        settings = GlobalSettings(base_path=Path("/tmp/x"))
        settings.integrations.anemll_forge_port = 70000
        assert any("anemll_forge_port" in e for e in settings.validate())


# -- chip check -----------------------------------------------------------------------


class TestChip:
    def test_192k_on_m5_is_refused(self, setup, chip):
        chip(5)
        launch, reason = resolve_forge_launch(setup.bundle, setup.integrations)
        assert launch is None
        assert "only the M6 Neural Engine" in reason
        assert "Apple M5 Max" in reason
        assert forge_mod.ENV_SKIP_CHIP_CHECK in reason

    def test_64k_bundle_runs_on_m5(self, tmp_path, setup, chip):
        chip(5)
        bundle = _write_bundle(tmp_path / "models" / "forge-64k", kind="64k")
        launch, reason = resolve_forge_launch(bundle, setup.integrations)
        assert reason == ""
        assert launch.draft.name == "dflash2_lut4_gptq.aimodel"

    def test_pre_m5_and_override(self, setup, chip, monkeypatch):
        chip(4)
        build = read_bundle(setup.bundle).builds[0]
        assert "M5 family and M6" in chip_problem(build)
        assert chip_problem(build, skip=True) == ""
        monkeypatch.setenv(forge_mod.ENV_SKIP_CHIP_CHECK, "1")
        assert chip_problem(build) == ""
        chip(None, "Apple Silicon")
        monkeypatch.delenv(forge_mod.ENV_SKIP_CHIP_CHECK)
        assert chip_problem(build) == ""  # unknown: Forge decides

    def test_setting_overrides_the_check(self, setup, chip):
        chip(5)
        setup.integrations.anemll_forge_skip_chip_check = True
        launch, reason = resolve_forge_launch(setup.bundle, setup.integrations)
        assert reason == "" and launch.skip_chip_check is True


# -- lifecycle against the fake forge.py ------------------------------------------------


def _group_alive(group: int) -> bool:
    try:
        os.killpg(group, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


class TestLifecycle:
    async def test_start_health_stop(self, setup, tmp_path, no_tokenizer):
        engine = _engine(setup, tmp_path)
        await engine.start()
        group = engine._process.pid
        try:
            stats = engine.get_stats()
            assert stats["running"] is True
            assert stats["engine_type"] == "anemll_forge"
            assert stats["context"] == 16384
            assert stats["max_concurrent_requests"] == 1
            assert engine.max_context_tokens == 16384
            assert engine._health["status"] == "ok"
            argv = json.loads((setup.checkout / "argv.json").read_text())
            assert argv[0] == "serve"
            assert argv[argv.index("--draft") + 1].endswith(
                "all3/dflash2_lut4_gptq_nohead.aimodel"
            )
            await engine.start()  # a second start keeps the running server
            assert engine._process.pid == group
            assert engine.process_memory_bytes() > 0
        finally:
            await engine.stop()
        assert not _group_alive(group)
        assert engine.get_stats()["running"] is False

    async def test_not_compiled_stops_with_the_compile_command(
        self, setup, tmp_path, no_tokenizer, monkeypatch
    ):
        monkeypatch.setenv("FAKE_FORGE_MODE", "compile")
        engine = _engine(setup, tmp_path)
        with pytest.raises(ForgeNotCompiledError) as error:
            await engine.start()
        message = str(error.value)
        assert "16 of 18 packages" in message
        assert "forge.py compile --build" in message
        assert "--ctx 16K" in message
        assert "wardex forge compile anemll-forge-qwen3.8-27B-192K" in message
        assert engine._process is None

    async def test_compile_on_start_when_allowed(
        self, setup, tmp_path, no_tokenizer, monkeypatch
    ):
        monkeypatch.setenv("FAKE_FORGE_MODE", "compile_then_serve")
        engine = _engine(setup, tmp_path, anemll_forge_allow_compile=True)
        await engine.start()
        try:
            assert engine.get_stats()["compiling"] is False
            assert engine.get_stats()["running"] is True
        finally:
            await engine.stop()

    async def test_startup_preload_never_compiles(
        self, setup, tmp_path, no_tokenizer, monkeypatch
    ):
        # A pinned Forge model must not hold every app start in "loading"
        # for the hours a compile takes, even with compiling allowed.
        monkeypatch.setenv("FAKE_FORGE_MODE", "compile_then_serve")
        engine = _engine(setup, tmp_path, anemll_forge_allow_compile=True)
        token = STARTUP_PRELOAD.set(True)
        try:
            with pytest.raises(ForgeNotCompiledError) as error:
                await engine.start()
        finally:
            STARTUP_PRELOAD.reset(token)
        assert "never compiled while Wardex starts" in str(error.value)
        assert engine._process is None

    async def test_pinned_preload_marks_the_startup(self, monkeypatch):
        seen = []
        pool = EnginePool()
        pool._entries = {"m": type("E", (), {"is_pinned": True})()}

        async def get_engine(model_id):
            seen.append(STARTUP_PRELOAD.get())

        monkeypatch.setattr(pool, "get_engine", get_engine)
        await pool.preload_pinned_models()
        assert seen == [True]
        assert STARTUP_PRELOAD.get() is False

    async def test_exit_during_start_reports_the_error(
        self, setup, tmp_path, no_tokenizer, monkeypatch
    ):
        monkeypatch.setenv("FAKE_FORGE_MODE", "crash")
        engine = _engine(setup, tmp_path)
        with pytest.raises(RuntimeError, match="Missing build manifest") as error:
            await engine.start()
        assert "loading target" not in str(error.value)
        assert engine._process is None

    async def test_start_refuses_the_wrong_chip(self, setup, tmp_path, chip):
        engine = _engine(setup, tmp_path)
        chip(5)
        with pytest.raises(RuntimeError, match="FP8 attention"):
            await engine.start()

    async def test_busy_configured_port_is_reported(
        self, setup, tmp_path, no_tokenizer
    ):
        import socket

        with socket.socket() as held:
            held.bind(("127.0.0.1", 0))
            held.listen()
            port = held.getsockname()[1]
            engine = _engine(setup, tmp_path, anemll_forge_port=port)
            with pytest.raises(RuntimeError, match=f"port {port} is in use"):
                await engine.start()


# -- requests ---------------------------------------------------------------------------


@pytest.fixture
async def running(setup, tmp_path, no_tokenizer, monkeypatch):
    monkeypatch.setenv("FAKE_FORGE_DELAY", "0.3")
    engine = _engine(setup, tmp_path)
    await engine.start()
    try:
        yield engine
    finally:
        await engine.stop()


def _last_request(setup) -> dict:
    return json.loads((setup.checkout / "last_request.json").read_text())


class TestRequests:
    async def test_streaming_chat_with_thinking(self, running, setup):
        outputs = [
            o
            async for o in running.stream_chat(
                [{"role": "user", "content": "hi"}],
                max_tokens=64,
                temperature=0.6,
                top_p=0.95,
                top_k=20,
                repetition_penalty=1.1,
                chat_template_kwargs={
                    "enable_thinking": True,
                    "reasoning_effort": "low",
                },
                thinking_budget=512,
                seed=7,
            )
        ]
        final = outputs[-1]
        assert final.finished is True
        assert final.text == "<think>Let me think. Done.</think>Hello world"
        assert "".join(o.new_text for o in outputs) == final.text
        assert final.prompt_tokens == 12
        assert final.completion_tokens == 5
        assert final.cached_tokens == 4
        assert final.finish_reason == "stop"
        body = _last_request(setup)
        assert body["model"] == "qwen38-27b-ane"
        assert body["stream"] is True
        assert body["stream_options"] == {"include_usage": True}
        assert body["chat_template_kwargs"] == {
            "enable_thinking": True,
            "reasoning_effort": "low",
        }
        assert body["thinking_budget"] == 512
        assert body["temperature"] == 0.6 and body["top_k"] == 20 and body["seed"] == 7
        assert "repetition_penalty" not in body

    async def test_non_streaming_chat_without_thinking(self, running, setup):
        output = await running.chat(
            [{"role": "user", "content": "hi"}],
            chat_template_kwargs={"enable_thinking": False},
            thinking_budget=512,
        )
        assert output.text == "Hello world"
        assert output.new_text == "Hello world"
        body = _last_request(setup)
        assert body["chat_template_kwargs"] == {"enable_thinking": False}
        assert "thinking_budget" not in body

    async def test_tool_calls_come_back_structured(self, running, setup):
        tools = [
            {
                "type": "function",
                "function": {"name": "get_weather", "parameters": {"type": "object"}},
            }
        ]
        history = [
            {"role": "user", "content": "weather?"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c0",
                        "function": {
                            "name": "get_weather",
                            "arguments": {"city": "Rome"},
                        },
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c0", "content": "sunny"},
            {"role": "user", "content": "and Paris?"},
        ]
        output = await running.chat(history, tools=tools)
        assert output.finish_reason == "tool_calls"
        assert output.tool_calls == [
            {"id": "call_abc", "name": "get_weather", "arguments": '{"city": "Paris"}'}
        ]
        body = _last_request(setup)
        assert body["tools"] == tools
        # Template-format arguments go to Forge as a JSON string.
        assert body["messages"][1]["tool_calls"][0]["function"]["arguments"] == (
            '{"city": "Rome"}'
        )

    async def test_requests_are_serialized(self, running, setup):
        seen_queue = []

        async def one():
            return await running.chat([{"role": "user", "content": "hi"}])

        tasks = [asyncio.create_task(one()) for _ in range(3)]
        for _ in range(40):
            await asyncio.sleep(0.02)
            seen_queue.append(running.get_stats()["queued_requests"])
            if running.active_request_count() == 3:
                break
        results = await asyncio.gather(*tasks)
        assert [r.text for r in results] == ["Hello world"] * 3
        assert (setup.checkout / "max_active").read_text() == "1"
        assert max(seen_queue) >= 1
        stats = running.get_stats()
        assert stats["requests"] == 3
        assert stats["queued_requests"] == 0
        assert stats["max_queued_requests"] == 2
        assert running.active_request_count() == 0

    async def test_forge_400_is_an_invalid_request(self, running):
        with pytest.raises(InvalidRequestError, match="context is 16384"):
            await running.chat([{"role": "user", "content": "TOO_LONG"}])
        assert running.active_request_count() == 0

    async def test_images_and_plain_completions_are_refused(self, running):
        image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}
        with pytest.raises(InvalidRequestError, match="text input only"):
            await running.chat([{"role": "user", "content": [image]}])
        with pytest.raises(InvalidRequestError, match="chat requests only"):
            await running.generate("Once upon a time")

    async def test_server_error_is_a_runtime_error(self, setup, tmp_path, no_tokenizer):
        engine = _engine(setup, tmp_path)
        engine._client = httpx.AsyncClient(
            base_url="http://forge",
            transport=httpx.MockTransport(lambda r: httpx.Response(500, text="boom")),
        )
        with pytest.raises(RuntimeError, match="HTTP 500"):
            await engine.chat([{"role": "user", "content": "hi"}])
        assert engine.get_live_requests() == {"prefilling": [], "generating": []}

    async def test_stream_cut_before_done_is_an_error(
        self, setup, tmp_path, no_tokenizer
    ):
        # Forge sends 200 and the first chunk before generating; a Neural
        # Engine failure then just closes the connection (seen on an M6).
        engine = _engine(setup, tmp_path)
        engine._log_path.parent.mkdir(parents=True, exist_ok=True)
        engine._log_path.write_text("loaded\n")
        first = 'data: {"choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}}]}\n\n'

        def handler(request):
            with open(engine._log_path, "a") as log:
                log.write(
                    "coreai_bridge.BridgeError: binding 1 (p64_8k): Request cancelled\n"
                )
            return httpx.Response(
                200, text=first, headers={"Content-Type": "text/event-stream"}
            )

        engine._client = httpx.AsyncClient(
            base_url="http://forge", transport=httpx.MockTransport(handler)
        )
        with pytest.raises(RuntimeError, match="stopped mid-response.*BridgeError"):
            await engine.chat([{"role": "user", "content": "hi"}])
        assert engine.get_live_requests() == {"prefilling": [], "generating": []}


class TestThinkingDefault:
    class _Tokenizer:
        def apply_chat_template(self, messages, **kwargs):
            self.kwargs = kwargs
            opens = (
                kwargs.get("enable_thinking", True) and kwargs["add_generation_prompt"]
            )
            return "<|im_start|>assistant\n" + ("<think>\n" if opens else "")

    def test_prompt_renders_with_forge_default_thinking_off(self, setup, tmp_path):
        engine = _engine(setup, tmp_path)
        engine._tokenizer = self._Tokenizer()
        messages = [{"role": "user", "content": "hi"}]
        # Forge's default is off; the Qwen template's is on. Wardex must render
        # like Forge or it streams the plain answer as reasoning.
        assert not engine._apply_chat_template(messages).endswith("<think>\n")
        assert engine._tokenizer.kwargs["enable_thinking"] is False
        assert engine._apply_chat_template(
            messages, chat_template_kwargs={"enable_thinking": True}
        ).endswith("<think>\n")
        assert forge_template_kwargs({"reasoning_effort": "low"}) == {
            "reasoning_effort": "low",
            "enable_thinking": False,
        }


# -- engine pool ------------------------------------------------------------------------


@pytest.fixture
def pool_with_forge(setup, tmp_path, monkeypatch):
    settings = GlobalSettings(base_path=tmp_path / "wardex")
    settings.integrations = setup.integrations
    monkeypatch.setattr("wardex.engine_pool.get_global_settings", lambda: settings)
    pool = EnginePool()
    entry = EngineEntry(
        model_id="anemll-forge-qwen3.8-27B-192K",
        model_path=str(setup.bundle),
        model_type="llm",
        engine_type="batched",
        estimated_size=16 * GIB,
        model_context_length=196608,
        model_format="anemll_forge",
    )
    pool._entries[entry.model_id] = entry
    return pool, entry


class TestEnginePool:
    def test_forge_bundles_use_the_forge_engine(self, pool_with_forge):
        pool, entry = pool_with_forge
        # Model settings cannot move a Forge bundle to another engine.
        assert (
            pool.external_engine_id(
                entry.model_id, SimpleNamespace(external_engine="splash")
            )
            == "anemll_forge"
        )
        engine = pool._external_engine_for(entry, None, "batched")
        assert isinstance(engine, AnemllForgeEngine)
        assert engine.launch.ctx == 16384
        assert pool._entry_runtime_resident_size(entry, None) == 16 * GIB
        target, reason = pool.splash_target(entry.model_id, None)
        assert target is None and "ANEMLL Forge" in reason

    def test_model_context_window_caps_the_forge_context(self, pool_with_forge):
        pool, entry = pool_with_forge
        engine = pool._external_engine_for(
            entry, SimpleNamespace(max_context_window=70000), "batched"
        )
        assert engine.launch.ctx == 65536

    async def test_wrong_chip_fails_the_load_with_the_reason(
        self, pool_with_forge, chip
    ):
        pool, entry = pool_with_forge
        chip(5)
        with pytest.raises(ModelLoadingError, match="only the M6 Neural Engine"):
            pool._external_engine_for(entry, None, "batched")
        assert "only the M6" in await pool.external_engine_problem(entry.model_id, None)

    async def test_pool_loads_and_unloads_the_forge_server(
        self, pool_with_forge, no_tokenizer
    ):
        pool, entry = pool_with_forge
        pool._get_final_ceiling = lambda: 0
        engine = await pool.get_engine(entry.model_id)
        try:
            assert isinstance(engine, AnemllForgeEngine)
            group = engine._process.pid
            status = next(
                m for m in pool.get_status()["models"] if m["id"] == entry.model_id
            )
            assert status["loaded"] is True
            assert status["external_engine"] == "anemll_forge"
            assert pool.external_process_memory_bytes() > 0
            output = await engine.chat([{"role": "user", "content": "hi"}])
            assert output.text == "Hello world"
        finally:
            await pool._unload_engine(entry.model_id)
        assert entry.engine is None
        assert not _group_alive(group)

    async def test_not_compiled_load_is_not_cached(
        self, pool_with_forge, no_tokenizer, monkeypatch
    ):
        # After `wardex forge compile` (or turning on Compile When Loading) the
        # next load must just work, without reloading the model list.
        pool, entry = pool_with_forge
        pool._get_final_ceiling = lambda: 0
        monkeypatch.setenv("FAKE_FORGE_MODE", "compile")
        with pytest.raises(ModelUnavailableError, match="has not compiled"):
            await pool.get_engine(entry.model_id)
        assert entry.load_failed is False
        monkeypatch.setenv("FAKE_FORGE_MODE", "ok")
        engine = await pool.get_engine(entry.model_id)
        try:
            assert isinstance(engine, AnemllForgeEngine)
        finally:
            await pool._unload_engine(entry.model_id)

    async def test_problem_is_empty_when_servable(self, pool_with_forge):
        pool, entry = pool_with_forge
        assert await pool.external_engine_problem(entry.model_id, None) == ""


# -- CLI --------------------------------------------------------------------------------


def test_cli_compile_dry_run(setup, tmp_path):
    base = tmp_path / "wardex-base"
    base.mkdir()
    (base / "settings.json").write_text(
        json.dumps(
            {
                "model": {"model_dirs": [str(tmp_path / "models")]},
                "integrations": {"anemll_forge_path": str(setup.checkout)},
            }
        )
    )
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        forge_mod.ENV_SKIP_CHIP_CHECK: "1",
    }
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "wardex.cli",
            "forge",
            "compile",
            "anemll-forge-qwen3.8-27B-192K",
            "--ctx",
            "64K",
            "--dry-run",
            "--base-path",
            str(base),
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    line = result.stdout.strip().splitlines()[-1]
    assert line.startswith(f"cd {setup.checkout} && ")
    assert "forge.py compile --build" in line
    assert "--ctx 64K" in line
    assert "all3/dflash2_lut4_gptq_nohead.aimodel" in line


# -- admin API --------------------------------------------------------------------------


async def _post_global(settings: GlobalSettings, **fields) -> dict:
    from wardex.admin import routes as admin_routes

    with patch.object(admin_routes, "_get_global_settings", lambda: settings):
        return await admin_routes.update_global_settings(
            request=admin_routes.GlobalSettingsRequest(**fields), is_admin=True
        )


class TestAdminAPI:
    async def test_forge_settings_are_validated_and_persisted(self, setup, tmp_path):
        from fastapi import HTTPException

        settings = GlobalSettings(base_path=tmp_path / "base")
        settings.base_path.mkdir()
        await _post_global(
            settings,
            anemll_forge_path=f"  {setup.checkout}  ",
            anemll_forge_ctx=65536,
            anemll_forge_drafter="gu2a3",
            anemll_forge_allow_compile=True,
        )
        restored = GlobalSettings.load(base_path=settings.base_path).integrations
        assert restored.anemll_forge_path == str(setup.checkout)
        assert (restored.anemll_forge_ctx, restored.anemll_forge_drafter) == (
            65536,
            "gu2a3",
        )
        assert restored.anemll_forge_allow_compile is True
        for fields in (
            {"anemll_forge_path": str(tmp_path / "missing")},
            {"anemll_forge_port": 70000},
            {"anemll_forge_ctx": -1},
            {"anemll_forge_startup_timeout_s": 0},
        ):
            with pytest.raises(HTTPException):
                await _post_global(settings, **fields)

    def test_global_settings_report_the_forge_checkout(self, setup, tmp_path):
        from fastapi import HTTPException

        from wardex.admin import routes as admin_routes

        def pool_not_ready():
            raise HTTPException(status_code=503, detail="Server not initialized")

        settings = GlobalSettings(base_path=tmp_path)
        settings.integrations = setup.integrations
        with patch.object(admin_routes, "_get_engine_pool", pool_not_ready):
            response = admin_routes._global_settings_response(settings)
        status = response["external_engines"]["anemll_forge"]
        assert status["available"] is True
        assert status["path"] == str(setup.checkout)
        assert status["python"].endswith(".venv/bin/python")
        assert response["integrations"]["anemll_forge_drafter"] == "auto"

    def test_model_list_reports_forge_compatibility(self, pool_with_forge, chip):
        from wardex.admin import routes as admin_routes

        pool, entry = pool_with_forge
        info = next(m for m in pool.get_status()["models"] if m["id"] == entry.model_id)
        assert info["model_format"] == "anemll_forge"
        rows = admin_routes._external_engines_for_model(pool, info, None)
        assert rows == [
            {
                "id": "anemll_forge",
                "label": "ANEMLL Forge",
                "compatible": True,
                "reason": "",
                "draft_repo": None,
            }
        ]
        chip(5)
        rows = admin_routes._external_engines_for_model(pool, info, None)
        assert rows[0]["compatible"] is False
        assert "M6" in rows[0]["reason"]
