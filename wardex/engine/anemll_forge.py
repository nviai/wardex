# SPDX-License-Identifier: Apache-2.0
"""ANEMLL Forge engine: serve a Core AI model through an ANEMLL Forge server.

ANEMLL Forge (https://github.com/Anemll/anemll-forge) runs Qwen3.8-27B on the
Apple Neural Engine from Core AI ``.aimodel`` packages, with a DFlash2
speculative drafter. Its weights are neither MLX nor GGUF, so a Forge bundle
is served only by this engine: ``start()`` launches ``forge.py serve`` from a
Forge checkout, with that checkout's own Python 3.11 environment, on a
loopback port and forwards chat requests to its OpenAI-compatible API.

Forge specifics this engine handles:

- A Core AI build is compiled for the ANE once per context cap and macOS
  build (minutes for 16K, about 2 h for 192K), and ``forge.py serve`` would
  start that compile itself. Wardex stops such a start and reports the exact
  ``forge.py compile`` command instead, unless compiling on start is allowed.
- The 192K packages of release 0.2.1 use FP8 attention, which the M5 ANE
  compiler rejects; they run on an M6 only. Builds that also carry M5
  functions (release 0.2, up to 64K) run on the M5 family.
- The server runs one request at a time, so requests queue here.
- Reasoning comes back as ``reasoning_content`` and is returned inside
  ``<think>`` tags for Wardex's reasoning parser; tool calls come back
  structured.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import json
import logging
import os
import re
import shlex
import subprocess
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from ..exceptions import InvalidRequestError
from ..forge_bundle import (
    ForgeBuild,
    ForgeBundle,
    _read_json,
    auto_drafter,
    bundle_display_size,
    read_bundle,
)
from ..utils.hardware import get_chip_name
from ..utils.proc_memory import get_phys_footprint, list_process_group_pids
from .base import GenerationOutput
from .external_process import (
    ExternalEngine,
    LiveRequest,
    StreamState,
    clean_env,
    count_chat_tokens,
    free_port,
    live_request_rows,
    openai_tool_call_messages,
    port_in_use,
    read_log,
    stop_group,
    watchdog_command,
)

# Set while Wardex preloads pinned models at startup. A Forge compile takes
# minutes to hours (2h+ at 192K, again after each macOS update), so the
# preload never compiles even with "allow compile" on: it would hold the
# server in "loading" for that long on every app start. Compiling is only
# done for a load the user starts.
STARTUP_PRELOAD: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "wardex_forge_startup_preload", default=False
)


def forge_template_kwargs(
    chat_template_kwargs: dict[str, Any] | None,
) -> dict[str, Any]:
    """Template kwargs with Forge's default: thinking off unless asked for."""
    merged = dict(chat_template_kwargs or {})
    if merged.get("enable_thinking") is None:
        merged["enable_thinking"] = False
    return merged


logger = logging.getLogger(__name__)

FORGE_ENGINE_ID = "anemll_forge"
FORGE_LABEL = "ANEMLL Forge"
# The model id Forge's server reports and expects.
FORGE_SERVED_MODEL = "qwen38-27b-ane"
FORGE_REPO_URL = "https://github.com/Anemll/anemll-forge"
FORGE_INSTALL_HINT = (
    "Clone https://github.com/Anemll/anemll-forge, create its Python 3.11 "
    "environment (python3.11 -m venv .venv && .venv/bin/pip install -r "
    "requirements-inference.txt), build the Swift bridge (bash "
    "coreai/swift_bridge/build.sh), then set its path in Integrations → "
    "ANEMLL Forge (docs/anemll-forge.md)"
)

# Environment overrides for the settings of the same meaning.
ENV_FORGE_PATH = "WARDEX_ANEMLL_FORGE_PATH"
ENV_FORGE_PYTHON = "WARDEX_ANEMLL_FORGE_PYTHON"
ENV_SKIP_CHIP_CHECK = "WARDEX_ANEMLL_FORGE_SKIP_CHIP_CHECK"
# Where Wardex looks for a checkout when none is configured.
_DEFAULT_CHECKOUTS = (Path.home() / "anemll-forge",)

DEFAULT_CTX = 16384  # forge.py serve's default context cap
STARTUP_TIMEOUT_SECONDS = 900  # loading compiled packages takes seconds to minutes
COMPILE_TIMEOUT_SECONDS = 4 * 3600  # a full 192K compile took 2 h 11 min on M6
STARTUP_POLL_SECONDS = 2
STOP_TIMEOUT_SECONDS = 60
REQUEST_TIMEOUT_SECONDS = 3600
STATUS_POLL_SECONDS = 5
LOG_TAIL_LINES = 6

# First-start compile announcement (Forge scripts/coreai_compile_guide.py).
_NOT_COMPILED = re.compile(
    r"\[ANE compile\]\s+(\d+) of (\d+) packages are not compiled yet"
)
# Compile times measured by the Forge authors on M6, for the error message.
_COMPILE_TIMES = {
    16384: "about 9 min",
    98304: "about 46 min",
    196608: "about 2 h 11 min",
}


# -- the Forge checkout ----------------------------------------------------------


@dataclass(frozen=True)
class ForgeInstall:
    checkout: Path
    python: Path


def _executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def find_forge_install(
    configured_path: str | None, configured_python: str | None = None
) -> tuple[ForgeInstall | None, str]:
    """The Forge checkout and Python to run it with; else why there is none.

    The environment variables override the settings. The Python defaults to
    the checkout's ``.venv``: compile caches are per Python executable, so
    serving must use the one that compiled.
    """
    raw = os.environ.get(ENV_FORGE_PATH) or configured_path
    candidates = [Path(raw).expanduser()] if raw else list(_DEFAULT_CHECKOUTS)
    checkout = None
    for candidate in candidates:
        if (candidate / "forge.py").is_file():
            checkout = candidate.resolve()
            break
    if checkout is None:
        if raw:
            return None, f"No ANEMLL Forge checkout at {raw} (forge.py is missing)"
        return None, f"ANEMLL Forge is not configured. {FORGE_INSTALL_HINT}"
    raw_python = os.environ.get(ENV_FORGE_PYTHON) or configured_python
    python = (
        Path(raw_python).expanduser()
        if raw_python
        else checkout / ".venv" / "bin" / "python"
    )
    if not _executable(python):
        return None, (
            f"No Python environment for ANEMLL Forge at {python}. In {checkout}, "
            "run: python3.11 -m venv .venv && .venv/bin/python -m pip install -r "
            "requirements-inference.txt (or set the Forge Python in Integrations)"
        )
    bridge_lib = os.environ.get("COREAI_BRIDGE_LIB")
    bridge = (
        Path(bridge_lib).expanduser()
        if bridge_lib
        else checkout / "coreai" / "swift_bridge" / "libcoreai_bridge.dylib"
    )
    if not bridge.is_file():
        return None, (
            f"The ANEMLL Forge Swift bridge is not built ({bridge} is missing). "
            f"In {checkout}, run: bash coreai/swift_bridge/build.sh"
        )
    return ForgeInstall(checkout, python), ""


# -- chip -------------------------------------------------------------------------


@functools.lru_cache(maxsize=1)
def chip_generation() -> tuple[int | None, str]:
    """(Apple M generation, chip name) of this Mac; generation None if unknown."""
    name = get_chip_name()
    match = re.search(r"\bM(\d+)\b", name)
    if match:
        return int(match.group(1)), name
    try:
        model = subprocess.run(
            ["/usr/sbin/sysctl", "-n", "hw.model"],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        model = ""
    # Mac17,x is an M5 and Mac18,x an M6 (the H-number minus 12).
    match = re.match(r"Mac(\d+),", model)
    if match and int(match.group(1)) >= 17:
        return int(match.group(1)) - 12, model
    return None, name


def _skip_chip_check(setting: bool) -> bool:
    value = os.environ.get(ENV_SKIP_CHIP_CHECK, "").strip().lower()
    return setting or value in ("1", "true", "yes", "on")


def chip_problem(build: ForgeBuild, skip: bool = False) -> str:
    """Why this Mac cannot run ``build``; empty when it can (or is unknown)."""
    if _skip_chip_check(skip):
        return ""
    generation, name = chip_generation()
    if generation is None:
        return ""  # Forge checks the SoC itself and reports it in its log.
    override = (
        f"set {ENV_SKIP_CHIP_CHECK}=1 or turn off the chip check in "
        "Integrations → ANEMLL Forge to try anyway"
    )
    if generation < 5:
        return (
            f"ANEMLL Forge runs on the M5 family and M6 Neural Engines; this "
            f"Mac has an {name} ({override})"
        )
    if build.needs_m6 and generation < 6:
        return (
            f"{build.path.name} uses FP8 attention, which only the M6 Neural "
            f"Engine compiles; this Mac has an {name}. The 192K packages "
            "(release 0.2.1) are M6 only; on the M5 family use the release 0.2 "
            f"bundle (anemll/anemll-forge-qwen3.8-27B, up to 64K) ({override})"
        )
    return ""


# -- launch plan ------------------------------------------------------------------


def ctx_label(ctx: int) -> str:
    return f"{ctx // 1024}K" if ctx % 1024 == 0 else str(ctx)


def parse_ctx(value: Any) -> int | None:
    """16384, "16384" or "16K" -> 16384; None or "" -> None."""
    if value in (None, ""):
        return None
    text = str(value).strip().upper()
    try:
        return int(text[:-1]) * 1024 if text.endswith("K") else int(text)
    except ValueError:
        return None


def choose_ctx(build: ForgeBuild, wanted: int | None) -> int:
    """The build's largest context entry within ``wanted`` (Forge's cap).

    Without a wish, Forge's default 16K; a wish below the smallest entry
    takes the smallest.
    """
    wanted = wanted or DEFAULT_CTX
    fit = [c for c in build.ctxs if c <= wanted]
    return fit[-1] if fit else build.ctxs[0]


def choose_drafter(bundle: ForgeBundle, setting: str | None) -> tuple[Path | None, str]:
    """(drafter package or None for plain decoding, problem).

    ``setting`` is "auto" (the release default), "off", a drafter folder or
    package name inside the bundle (e.g. "gu2a3"), or a package path.
    """
    value = (setting or "auto").strip()
    if value.lower() in ("off", "none", "plain", "false", "0"):
        return None, ""
    if value.lower() in ("auto", "on", "default", ""):
        draft = auto_drafter(bundle)
        if draft is None:
            return None, (
                f"{bundle.root.name} has no DFlash2 drafter under drafter/; "
                "download it, or set the Forge drafter to off (slower)"
            )
        return draft, ""
    for path in bundle.drafters:
        if value in (path.parent.name, path.name, path.stem):
            return path, ""
    path = Path(value).expanduser()
    if path.suffix == ".aimodel" and path.is_dir():
        return path, ""
    names = sorted(
        {p.parent.name for p in bundle.drafters if p.parent.name != "drafter"}
    )
    return None, (
        f"No drafter '{value}' in {bundle.root.name}"
        + (f" (it has: {', '.join(names)})" if names else "")
    )


@dataclass(frozen=True)
class ForgeLaunch:
    """How Wardex runs ``forge.py serve`` for one bundle."""

    install: ForgeInstall
    bundle: ForgeBundle
    build: ForgeBuild
    ctx: int
    draft: Path | None
    port: int | None = None  # None: a free port
    startup_timeout: float = STARTUP_TIMEOUT_SECONDS
    allow_compile: bool = False
    skip_chip_check: bool = False
    extra_env: dict[str, str] = field(default_factory=dict)

    def serve_command(self, port: int) -> list[str]:
        command = [
            str(self.install.python),
            "-u",
            str(self.install.checkout / "forge.py"),
            "serve",
            "--runtime",
            "coreai",
            "--model",
            str(self.bundle.model_dir),
            "--build",
            str(self.build.path),
            "--ctx",
            str(self.ctx),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ]
        if self.draft is None:
            command.append("--plain")
        else:
            command += ["--draft", str(self.draft), "--drafter", str(self.draft.parent)]
        return command

    def compile_command(self) -> list[str]:
        command = [
            str(self.install.python),
            str(self.install.checkout / "forge.py"),
            "compile",
            "--build",
            str(self.build.path),
        ]
        if self.ctx < self.build.max_ctx:
            command += ["--ctx", ctx_label(self.ctx)]
        if self.draft is not None:
            command += ["--draft", str(self.draft)]
        return command

    def compile_hint(self) -> str:
        return f"cd {shlex.quote(str(self.install.checkout))} && " + shlex.join(
            self.compile_command()
        )

    def doctor_command(self) -> list[str]:
        return [
            str(self.install.python),
            str(self.install.checkout / "forge.py"),
            "doctor",
        ]


def resolve_forge_launch(
    model_path: str | Path,
    integrations: Any,
    max_context_window: int | None = None,
) -> tuple[ForgeLaunch | None, str]:
    """How to serve the bundle at ``model_path``; else why it cannot be served.

    ``integrations`` is Wardex's IntegrationSettings. A model's
    ``max_context_window`` caps the context like the global Forge context.
    """
    bundle = read_bundle(model_path)
    if bundle is None:
        return None, f"{Path(model_path).name} is not an ANEMLL Forge bundle"
    install, reason = find_forge_install(
        getattr(integrations, "anemll_forge_path", None),
        getattr(integrations, "anemll_forge_python", None),
    )
    if install is None:
        return None, reason
    skip = bool(getattr(integrations, "anemll_forge_skip_chip_check", False))
    builds = [b for b in bundle.builds if not chip_problem(b, skip)]
    if not builds:
        return None, chip_problem(bundle.builds[0], skip)
    wanted = max_context_window or parse_ctx(
        getattr(integrations, "anemll_forge_ctx", None)
    )
    # The build whose entries reach furthest toward the wish.
    build = max(builds, key=lambda b: (choose_ctx(b, wanted), -b.max_ctx))
    draft, reason = choose_drafter(
        bundle, getattr(integrations, "anemll_forge_drafter", "auto")
    )
    if reason:
        return None, reason
    port = getattr(integrations, "anemll_forge_port", None)
    timeout = getattr(integrations, "anemll_forge_startup_timeout_s", None)
    return (
        ForgeLaunch(
            install=install,
            bundle=bundle,
            build=build,
            ctx=choose_ctx(build, wanted),
            draft=draft,
            port=int(port) if port else None,
            startup_timeout=float(timeout or STARTUP_TIMEOUT_SECONDS),
            allow_compile=bool(
                getattr(integrations, "anemll_forge_allow_compile", False)
            ),
            skip_chip_check=skip,
        ),
        "",
    )


class ForgeNotCompiledError(RuntimeError):
    """Forge would compile the build for the ANE first (minutes to hours)."""


def not_compiled_message(
    launch: ForgeLaunch, missing: int, total: int, *, at_startup: bool = False
) -> str:
    when = _COMPILE_TIMES.get(
        launch.ctx, "minutes to hours, depending on the context cap"
    )
    return (
        f"ANEMLL Forge has not compiled {launch.build.path.name} for this Mac at "
        f"the {ctx_label(launch.ctx)} context cap yet ({missing} of {total} "
        "packages; compiling is needed once per context cap and macOS version). "
        f"Compile it once ({when} on M6) with the Python Wardex runs Forge with:\n"
        f"  {launch.compile_hint()}\n"
        f"or run: wardex forge compile {launch.bundle.root.name}\n"
        + (
            "Pinned models are never compiled while Wardex starts; load the model "
            "yourself with Compile When Loading on to compile it."
            if at_startup
            else "Or turn on Compile When Loading in Integrations → ANEMLL Forge."
        )
    )


def _failure_summary(path: Path, offset: int) -> str:
    """Why a Forge start failed, from what it logged since ``offset``.

    forge.py reports refusals as ``forge.py ...: error: ...``; a crash ends in
    a Python exception line.
    """
    lines = read_log(path, offset)
    errors = [
        line
        for line in lines
        if re.search(r"\berror\b|Error:|Unsupported|Missing|Traceback", line)
        and not line.startswith("[ANE compile]")
    ]
    return "\n".join((errors or lines)[-LOG_TAIL_LINES:])


def forge_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """OpenAI-format text messages for Forge, which reads no images."""
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if isinstance(part, dict) and part.get("type") not in (
                None,
                "text",
                "input_text",
            ):
                raise InvalidRequestError(
                    f"{FORGE_LABEL} models take text input only, not "
                    f"{part.get('type')!r} content"
                )
    return openai_tool_call_messages(messages)


# -- engine -------------------------------------------------------------------------


class AnemllForgeEngine(ExternalEngine):
    """Serves one ANEMLL Forge bundle through a ``forge.py serve`` process."""

    external_engine_id = FORGE_ENGINE_ID

    def __init__(self, model_id: str, launch: ForgeLaunch, log_dir: Path) -> None:
        self._model_id = model_id
        self._launch = launch
        self._path = launch.bundle.root
        self._process: subprocess.Popen | None = None
        self._client: httpx.AsyncClient | None = None
        self._base_url = ""
        self._log_path = log_dir / (re.sub(r"[^\w.-]+", "_", model_id) + ".log")
        self._log_offset = 0
        # Forge runs one request at a time; later ones wait here.
        self._slot = asyncio.Lock()
        self._active = 0
        self._waiting = 0
        self._requests = 0
        self._max_waiting = 0
        self._live: dict[str, LiveRequest] = {}
        self._weights_size: int | None = None
        self._tokenizer: Any = None
        self._model_type: str | None = None
        self._health: dict[str, Any] | None = None
        self._status_task: asyncio.Task | None = None
        self._compiling = False

    # -- identity ------------------------------------------------------------------

    @property
    def model_name(self) -> str:
        return str(self._path)

    @property
    def tokenizer(self) -> Any:
        return self._tokenizer

    @property
    def model_type(self) -> str | None:
        return self._model_type

    @property
    def launch(self) -> ForgeLaunch:
        return self._launch

    @property
    def log_path(self) -> Path:
        return self._log_path

    @property
    def max_context_tokens(self) -> int:
        """The context cap Forge was started with."""
        return self._launch.ctx

    def active_request_count(self) -> int:
        return self._active + self._waiting

    def has_active_requests(self) -> bool:
        return self.active_request_count() > 0

    @property
    def runtime_failed_reason(self) -> str | None:
        """Why Forge stopped serving, when its process exited on its own."""
        process = self._process
        if process is None or process.poll() is None:
            return None
        return (
            f"ANEMLL Forge exited with code {process.returncode}: "
            f"{_failure_summary(self._log_path, self._log_offset)} "
            f"(log: {self._log_path})"
        )

    @contextlib.contextmanager
    def outside_requests(self, count: int = 1):
        """Count requests sent to Forge's API directly (the benchmark) as active."""
        self._active += count
        try:
            yield
        finally:
            self._active -= count

    # -- lifecycle -----------------------------------------------------------------

    def _load_tokenizer(self) -> None:
        from transformers import AutoTokenizer

        model_dir = self._launch.bundle.model_dir
        self._tokenizer = AutoTokenizer.from_pretrained(str(model_dir))
        config = _read_json(model_dir / "config.json") or {}
        self._model_type = config.get("model_type")

    def _choose_port(self) -> int:
        port = self._launch.port
        if port is None:
            return free_port()
        if port_in_use(port):
            raise RuntimeError(
                f"ANEMLL Forge port {port} is in use; stop what listens there or "
                "clear the Forge port in Integrations to use a free one"
            )
        return port

    async def start(self) -> None:
        # Request paths call start() on loaded engines; never launch twice.
        if self._process is not None:
            if self._process.poll() is None:
                return
            raise RuntimeError(self.runtime_failed_reason)
        problem = chip_problem(self._launch.build, self._launch.skip_chip_check)
        if problem:
            raise RuntimeError(problem)
        await asyncio.to_thread(self._load_tokenizer)
        port = self._choose_port()
        self._base_url = f"http://127.0.0.1:{port}"
        self._client = httpx.AsyncClient(
            base_url=self._base_url, timeout=REQUEST_TIMEOUT_SECONDS
        )
        command = self._launch.serve_command(port)
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        logger.info(
            "ANEMLL Forge: starting %s (log: %s)", shlex.join(command), self._log_path
        )
        env = clean_env({"PYTHONUNBUFFERED": "1", **self._launch.extra_env})
        with open(self._log_path, "ab") as log:
            self._log_offset = log.tell()
            self._process = subprocess.Popen(
                watchdog_command(command, "forge-watchdog"),
                stdout=log,
                stderr=subprocess.STDOUT,
                env=env,
                cwd=str(self._launch.install.checkout),
                start_new_session=True,
            )
        try:
            await self._wait_until_ready()
            await self._refresh_health()
            self._status_task = asyncio.create_task(self._poll_health())
        except BaseException:
            await self.stop()
            raise

    def _compile_announcement(self) -> tuple[int, int] | None:
        for line in read_log(self._log_path, self._log_offset):
            match = _NOT_COMPILED.search(line)
            if match:
                return int(match.group(1)), int(match.group(2))
        return None

    async def _healthy(self) -> bool:
        try:
            response = await self._client.get("/health", timeout=2)
            data = response.json()
        except (httpx.HTTPError, ValueError):
            return False
        return (
            response.status_code == 200
            and isinstance(data, dict)
            and (data.get("status") in (None, "ok"))
        )

    async def _wait_until_ready(self) -> None:
        launch = self._launch
        deadline = time.monotonic() + launch.startup_timeout
        while time.monotonic() < deadline:
            if self._process.poll() is not None:
                raise RuntimeError(
                    f"ANEMLL Forge exited with code {self._process.returncode} "
                    f"while loading {self._path.name}: "
                    f"{_failure_summary(self._log_path, self._log_offset)} "
                    f"(log: {self._log_path})"
                )
            if not self._compiling:
                compile_plan = self._compile_announcement()
                if compile_plan is not None:
                    at_startup = STARTUP_PRELOAD.get()
                    if not launch.allow_compile or at_startup:
                        raise ForgeNotCompiledError(
                            not_compiled_message(
                                launch, *compile_plan, at_startup=at_startup
                            )
                        )
                    self._compiling = True
                    deadline = max(deadline, time.monotonic() + COMPILE_TIMEOUT_SECONDS)
                    logger.warning(
                        "ANEMLL Forge: compiling %d of %d packages of %s for the ANE "
                        "first (log: %s)",
                        *compile_plan,
                        launch.build.path.name,
                        self._log_path,
                    )
            if await self._healthy():
                self._compiling = False
                logger.info(
                    "ANEMLL Forge: serving %s at %s", self._model_id, self._base_url
                )
                return
            await asyncio.sleep(STARTUP_POLL_SECONDS)
        raise RuntimeError(
            f"ANEMLL Forge did not serve {self._path.name} within "
            f"{int(launch.startup_timeout)}s; see {self._log_path}"
        )

    async def _refresh_health(self) -> None:
        if self._client is None:
            return
        task = asyncio.current_task()
        cancelling = task.cancelling()
        try:
            response = await self._client.get("/health", timeout=2)
            response.raise_for_status()
            data = response.json()
        except Exception:
            if task.cancelling() > cancelling:
                raise asyncio.CancelledError from None
            logger.debug("ANEMLL Forge: failed to fetch /health", exc_info=True)
            return
        if isinstance(data, dict):
            self._health = data

    async def _poll_health(self) -> None:
        while True:
            await asyncio.sleep(STATUS_POLL_SECONDS)
            await self._refresh_health()

    async def stop(self) -> None:
        task, self._status_task = self._status_task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if self._client is not None:
            await self._client.aclose()
            self._client = None
        process, self._process = self._process, None
        if process is None:
            return
        # forge.py passes SIGTERM on to its server and waits for it.
        await stop_group(process, STOP_TIMEOUT_SECONDS, FORGE_LABEL)

    # -- requests ------------------------------------------------------------------

    @staticmethod
    def _request_body(
        messages: list[dict[str, Any]],
        max_tokens: int,
        temperature: float,
        top_p: float,
        top_k: int,
        min_p: float,
        presence_penalty: float,
        tools: list[dict] | None,
        kwargs: dict[str, Any],
    ) -> dict[str, Any]:
        """Wardex's resolved request as a Forge chat completion request.

        Forge reads temperature, top_p, top_k (0 means its default 20),
        min_p, presence_penalty, max_tokens, stop, seed, tools and
        chat_template_kwargs; it has no repetition or frequency penalty.
        """
        body: dict[str, Any] = {
            "model": FORGE_SERVED_MODEL,
            "messages": forge_messages(messages),
            "max_tokens": max_tokens,
            "temperature": temperature,
            "top_p": top_p,
            "top_k": top_k,
            "min_p": min_p,
            "presence_penalty": presence_penalty,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        for key in ("stop", "seed"):
            if kwargs.get(key) is not None:
                body[key] = kwargs[key]
        if tools:
            body["tools"] = tools
        template = kwargs.get("chat_template_kwargs") or {}
        forwarded = {
            key: template[key]
            for key in ("enable_thinking", "reasoning_effort", "preserve_thinking")
            if template.get(key) is not None
        }
        if forwarded:
            body["chat_template_kwargs"] = forwarded
        # Wardex's resolved budget; Forge closes the thinking at it.
        budget = kwargs.get("thinking_budget")
        if budget is not None and forwarded.get("enable_thinking"):
            body["thinking_budget"] = int(budget)
        penalty = kwargs.get("repetition_penalty")
        if penalty not in (None, 1.0) or kwargs.get("frequency_penalty"):
            logger.debug(
                "ANEMLL Forge has no repetition or frequency penalty; ignoring them"
            )
        return body

    async def _stream(
        self, body: dict[str, Any], request_id: str | None = None
    ) -> AsyncIterator[GenerationOutput]:
        if self._client is None:
            raise RuntimeError("ANEMLL Forge engine is not started")
        request_id = request_id or uuid.uuid4().hex
        self._requests += 1
        self._waiting += 1
        if self._slot.locked():
            # Another request holds Forge's one slot; this one queues.
            self._max_waiting = max(self._max_waiting, self._waiting)
        waiting = True
        try:
            async with self._slot:
                self._waiting -= 1
                waiting = False
                async for output in self._stream_one(body, request_id):
                    yield output
        finally:
            if waiting:
                self._waiting -= 1

    async def _stream_one(
        self, body: dict[str, Any], request_id: str
    ) -> AsyncIterator[GenerationOutput]:
        state = StreamState()
        live = LiveRequest(time.monotonic(), body.get("max_tokens"))
        try:
            log_offset = self._log_path.stat().st_size
        except OSError:
            log_offset = 0
        self._live[request_id] = live
        self._active += 1
        try:
            async with self._client.stream(
                "POST", "/v1/chat/completions", json=body
            ) as response:
                if response.status_code != 200:
                    detail = (await response.aread()).decode(errors="replace")
                    with contextlib.suppress(ValueError, AttributeError):
                        detail = json.loads(detail)["error"]["message"]
                    if 400 <= response.status_code < 500:
                        raise InvalidRequestError(f"{FORGE_LABEL}: {str(detail)[:500]}")
                    raise RuntimeError(
                        f"{FORGE_LABEL} returned HTTP {response.status_code}: "
                        f"{str(detail)[:500]}"
                    )
                async for chunk in self._chunks(response, self._log_path, log_offset):
                    state.usage = chunk.get("usage") or state.usage
                    for choice in chunk.get("choices") or []:
                        piece, produced = state.add_choice(choice)
                        if not produced:
                            continue
                        live.add_tokens(self._count_tokens(piece), time.monotonic())
                        now = time.perf_counter()
                        state.first_token_at = state.first_token_at or now
                        yield GenerationOutput(
                            text=state.text,
                            new_text=piece,
                            finished=False,
                            first_token_at=state.first_token_at,
                            generated_at=now,
                        )
            yield self._final_output(state)
        finally:
            self._live.pop(request_id, None)
            self._active -= 1

    @staticmethod
    async def _chunks(
        response: httpx.Response, log_path: Path, log_offset: int
    ) -> AsyncIterator[dict[str, Any]]:
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                return
            chunk = json.loads(data)
            if chunk.get("error"):
                raise RuntimeError(f"{FORGE_LABEL} error: {chunk['error']}")
            yield chunk
        # Forge has already sent 200 when generation starts; a failure inside
        # it (e.g. a Neural Engine BridgeError) just closes the stream. Treat
        # an end without [DONE] as an error, not as an empty answer.
        raise RuntimeError(
            f"{FORGE_LABEL} stopped mid-response: "
            f"{_failure_summary(log_path, log_offset) or 'no error logged'} "
            f"(log: {log_path})"
        )

    @staticmethod
    def _final_output(state: StreamState) -> GenerationOutput:
        closing = state.close_think()
        details = state.usage.get("prompt_tokens_details") or {}
        calls = state.tool_calls()
        return GenerationOutput(
            text=state.text,
            new_text=closing,
            finished=True,
            finish_reason="tool_calls" if calls else state.finish_reason,
            prompt_tokens=state.usage.get("prompt_tokens", 0),
            completion_tokens=state.usage.get("completion_tokens", 0),
            cached_tokens=details.get("cached_tokens", 0),
            tool_calls=calls,
            first_token_at=state.first_token_at,
            generated_until=time.perf_counter(),
        )

    @staticmethod
    async def _collect(outputs: AsyncIterator[GenerationOutput]) -> GenerationOutput:
        final = None
        async for output in outputs:
            final = output
        final.new_text = final.text
        return final

    # -- chat ----------------------------------------------------------------------

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        max_tokens: int = 256,
        temperature: float = 0.7,
        top_p: float = 0.9,
        top_k: int = 0,
        min_p: float = 0.0,
        repetition_penalty: float = 1.0,
        presence_penalty: float = 0.0,
        tools: list[dict] | None = None,
        **kwargs,
    ) -> AsyncIterator[GenerationOutput]:
        body = self._request_body(
            messages,
            max_tokens,
            temperature,
            top_p,
            top_k,
            min_p,
            presence_penalty,
            tools,
            {**kwargs, "repetition_penalty": repetition_penalty},
        )
        async for output in self._stream(body, kwargs.get("_request_id")):
            yield output

    async def chat(self, messages: list[dict[str, Any]], **kwargs) -> GenerationOutput:
        return await self._collect(self.stream_chat(messages, **kwargs))

    def count_chat_tokens(
        self, messages, tools=None, chat_template_kwargs=None, is_partial=None
    ) -> int:
        return count_chat_tokens(
            self._tokenizer,
            messages,
            tools,
            forge_template_kwargs(chat_template_kwargs),
            label=FORGE_LABEL,
        )

    def _apply_chat_template(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict] | None = None,
        chat_template_kwargs: dict[str, Any] | None = None,
        is_partial: bool | None = None,
        add_generation_prompt: bool | None = None,
    ) -> str:
        """Render the prompt the way Forge will, for Wardex's thinking detection.

        Forge turns thinking off unless the request asks for it, while the
        Qwen3.8 template defaults to on. Rendering with the template default
        made Wardex's parser expect an open ``<think>`` and stream the plain
        answer as reasoning.
        """
        if self._tokenizer is None:
            return ""
        template_kwargs: dict[str, Any] = {
            "tokenize": False,
            "add_generation_prompt": (
                not bool(is_partial)
                if add_generation_prompt is None
                else bool(add_generation_prompt)
            ),
            **forge_template_kwargs(chat_template_kwargs),
        }
        if is_partial:
            template_kwargs["continue_final_message"] = True
            template_kwargs["add_generation_prompt"] = False
        if tools:
            template_kwargs["tools"] = tools
        messages = [
            {k: v for k, v in m.items() if k != "partial"} if isinstance(m, dict) else m
            for m in messages
        ]
        return self._tokenizer.apply_chat_template(messages, **template_kwargs)

    async def stream_generate(
        self, prompt: str | list[int], **kwargs
    ) -> AsyncIterator[GenerationOutput]:
        raise InvalidRequestError(
            f"{FORGE_LABEL} models serve chat requests only; use "
            "/v1/chat/completions, /v1/responses or /v1/messages"
        )
        yield  # pragma: no cover - makes this an async generator

    async def generate(self, prompt: str | list[int], **kwargs) -> GenerationOutput:
        return await self._collect(self.stream_generate(prompt, **kwargs))

    # -- stats -----------------------------------------------------------------------

    def get_stats(self) -> dict[str, Any]:
        health = self._health or {}
        launch = self._launch
        return {
            "engine_type": FORGE_ENGINE_ID,
            "model_name": self.model_name,
            "server": self._base_url,
            "log_path": str(self._log_path),
            "running": self._process is not None and self._process.poll() is None,
            "compiling": self._compiling,
            "build": str(launch.build.path),
            "context": launch.ctx,
            "drafter": str(launch.draft) if launch.draft else None,
            "speculative": launch.draft is not None,
            "python": str(launch.install.python),
            "requests": self._requests,
            "active_requests": self._active,
            # Forge runs one request at a time; the rest wait in Wardex.
            "max_concurrent_requests": 1,
            "queued_requests": self._waiting,
            "max_queued_requests": self._max_waiting,
            "process_memory_bytes": self.process_memory_bytes(),
            "memory_budget_bytes": 0,
            "health": {
                key: health.get(key)
                for key in (
                    "model_release",
                    "model_build",
                    "kv_cache_dtype",
                    "soc_class",
                    "active_context_entry",
                    "position",
                    "prefill",
                    "decode",
                    "decode_live",
                )
                if key in health
            },
        }

    def get_cache_stats(self) -> dict[str, Any] | None:
        return None

    def get_live_requests(self) -> dict[str, list[dict[str, Any]]]:
        return live_request_rows(self._live)

    # -- benchmark and memory --------------------------------------------------------

    def benchmark_endpoint(self) -> dict[str, Any]:
        """Forge's own API for the admin benchmark, thinking off."""
        if self._process is None or self._process.poll() is not None:
            raise RuntimeError("ANEMLL Forge engine is not started")
        return {
            "base_url": f"{self._base_url}/v1",
            "api_key": "",
            "model": FORGE_SERVED_MODEL,
            "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
        }

    def _group_pids(self) -> list[int]:
        if self._process is None or self._process.poll() is not None:
            return []
        return list_process_group_pids(self._process.pid)

    def _weights_bytes(self) -> int:
        if self._weights_size is None:
            self._weights_size = bundle_display_size(
                self._launch.bundle, self._launch.build
            )
        return self._weights_size

    def process_memory_bytes(self) -> int:
        """Memory the running Forge holds; at least its packages' size.

        ANE programs live in unified memory the process footprint may not
        charge in full, so the build's size on disk is the floor.
        """
        pids = self._group_pids()
        if not pids:
            return 0
        footprint = sum(get_phys_footprint(pid) for pid in pids)
        return max(footprint, self._weights_bytes())

    def _count_tokens(self, text: str) -> int:
        # Speculative decoding streams several tokens per chunk.
        if not text or self._tokenizer is None:
            return 1
        return max(1, len(self._tokenizer.encode(text, add_special_tokens=False)))
