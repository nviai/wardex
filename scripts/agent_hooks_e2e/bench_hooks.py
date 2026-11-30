# SPDX-License-Identifier: Apache-2.0
"""The hooks the benchmark gives Claude Code: what ``wardex hooks install``
writes, made measurable.

``claude_settings`` takes the same ``install.build_hooks`` output a real
install produces (http hooks with the hook token, plus the ``wardex-hook``
sh/curl shim for Bash PreToolUse and SessionStart) and changes only where
calls go, so each one is logged:

- command hooks run ``hook_logger.py <shim> hook <event> --agent claude``;
- http hooks POST to ``LoggingProxy``, which forwards to the server and logs.
  Claude Code fills the ``X-Wardex-Bench-Log`` header from ``$BENCH_HOOK_LOG``
  (``allowedEnvVars``), so each run's calls land in its own log file.

The shim and its curl config go to a bench directory, never to the server's
``<base>/hooks/``, so the user's installed shim is left as it is. Its pause
check and fail-policy fallback still read the server's base path. Nothing is
written to ~/.claude or ~/.codex.
"""

from __future__ import annotations

import copy
import dataclasses
import http.client
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
sys.path.insert(0, str(HERE))

from hook_logger import append_log, log_entry  # noqa: E402

from wardex.agent_hooks import install  # noqa: E402
from wardex.agent_hooks.config import ensure_hook_token  # noqa: E402

LOG_HEADER = "X-Wardex-Bench-Log"
LOG_ENV = "BENCH_HOOK_LOG"
HOP_HEADERS = {"host", "content-length", "connection", LOG_HEADER.lower()}


@dataclasses.dataclass
class BenchRuntime(install.Runtime):
    """``install.Runtime`` whose shim lives in ``hooks_dir``."""

    hooks_dir: Path | None = None

    @property
    def shim_path(self) -> Path:
        return Path(self.hooks_dir) / install.SHIM_NAME

    @property
    def curl_config_path(self) -> Path:
        return Path(self.hooks_dir) / install.CURL_CONFIG_NAME


def bench_runtime(hooks_dir: Path, base_path: str | Path | None = None) -> BenchRuntime:
    """The running server's runtime (base path, URL, curl) with the shim in
    ``hooks_dir``. Fail policy ``open``, as in the benchmark's settings."""
    rt = install.Runtime.load(base_path)
    return BenchRuntime(
        base_path=rt.base_path,
        base_url=rt.base_url,
        fail_policy="open",
        curl=rt.curl,
        hooks_dir=Path(hooks_dir),
    )


def claude_settings(
    runtime: BenchRuntime, proxy_url: str, python: str = sys.executable
) -> dict:
    """``{"hooks": ...}`` for ``claude --settings``; writes the shim."""
    token = ensure_hook_token(runtime.base_path)
    install.write_shim(runtime, token)  # the shim talks to the server itself
    hooks = install.build_hooks(
        "claude", runtime=dataclasses.replace(runtime, base_url=proxy_url), token=token
    )
    return {"hooks": instrument(hooks, python)}


def instrument(hooks: dict, python: str = sys.executable) -> dict:
    """Route every handler of an installed hooks block through a logger."""
    out = copy.deepcopy(hooks)
    logger = str(HERE / "hook_logger.py")
    for groups in out.values():
        for group in groups:
            for handler in group["hooks"]:
                if handler.get("type") == "command":
                    handler["args"] = [logger, handler["command"], *handler.get("args", [])]
                    handler["command"] = python
                elif handler.get("type") == "http":
                    handler.setdefault("headers", {})[LOG_HEADER] = "${" + LOG_ENV + "}"
                    allowed = handler.setdefault("allowedEnvVars", [])
                    if LOG_ENV not in allowed:
                        allowed.append(LOG_ENV)
    return out


class LoggingProxy:
    """Forwards hook POSTs to the server and logs each call like hook_logger.

    ``latency_ms`` of an http entry is the proxy's round trip to the server;
    Claude Code's own client time is not included.
    """

    def __init__(self, upstream: str, host: str = "127.0.0.1", port: int = 0):
        parsed = urllib.parse.urlsplit(upstream)
        self.upstream = (parsed.hostname or "127.0.0.1", parsed.port or 80)
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):  # noqa: N802
                proxy._forward(self)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer((host, port), Handler)
        self.server.daemon_threads = True
        self.url = f"http://{host}:{self.server.server_address[1]}"
        self._thread: threading.Thread | None = None

    def start(self) -> LoggingProxy:
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def __enter__(self) -> LoggingProxy:
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    def _forward(self, req: BaseHTTPRequestHandler) -> None:
        body = req.rfile.read(int(req.headers.get("Content-Length") or 0))
        headers = {k: v for k, v in req.headers.items() if k.lower() not in HOP_HEADERS}
        t0 = time.perf_counter()
        try:
            conn = http.client.HTTPConnection(*self.upstream, timeout=install.HOOK_TIMEOUT_S)
            conn.request("POST", req.path, body=body, headers=headers)
            resp = conn.getresponse()
            status, reply = resp.status, resp.read()
            conn.close()
        except OSError:
            # Same as the server being down: Claude Code fails the hook open.
            status, reply = 502, b""
        ms = (time.perf_counter() - t0) * 1000
        append_log(
            req.headers.get(LOG_HEADER) or None,
            log_entry(body, reply if status == 200 else b"", 0 if status == 200 else status, ms, "http"),
        )
        req.send_response(status)
        req.send_header("Content-Type", "application/json")
        req.send_header("Content-Length", str(len(reply)))
        req.end_headers()
        req.wfile.write(reply)
