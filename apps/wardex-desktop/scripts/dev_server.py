#!/usr/bin/env python3
"""A stand-in for the Wardex server, for working on the desktop shell.

It answers `/health` and a few pages under `/admin`, which is enough to
exercise the shell's process handling and its window without the full
Python stack. The Rust tests in `src/server.rs` start it too.

    WARDEX_PYTHON_OVERRIDE=/usr/bin/python3 \\
    WARDEX_DEV_SERVER_SCRIPT=$(pwd)/apps/wardex-desktop/scripts/dev_server.py \\
    cargo run --manifest-path apps/wardex-desktop/Cargo.toml
"""

from __future__ import annotations

import argparse
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PAGE = """<!doctype html>
<meta charset="utf-8">
<title>Wardex (stand-in server)</title>
<body style="font: 15px system-ui; margin: 3rem">
<h1>Stand-in dashboard</h1>
<p>Path: <code>{path}</code></p>
<p><a href="/admin/chat">Chat page</a> ·
<a href="https://example.com/" target="_blank" rel="noopener">An outside link</a></p>
</body>
"""


class StubHandler(BaseHTTPRequestHandler):
    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - http.server convention
        url = urlparse(self.path)
        if url.path == "/health":
            body = json.dumps({"status": "ok", "stub": True}).encode()
            self._send(200, body, "application/json")
        elif url.path == "/admin/auto-login":
            target = parse_qs(url.query).get("redirect", ["/admin/dashboard"])[0]
            self.send_response(302)
            self.send_header("Location", target if target.startswith("/admin") else "/admin")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif url.path.startswith("/admin"):
            self._send(200, PAGE.format(path=self.path).encode(), "text/html; charset=utf-8")
        else:
            self._send(404, b"", "text/plain")

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        # To stderr, which the shell appends to the server log.
        sys.stderr.write("dev_server: " + (format % args) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), StubHandler)
    print(f"dev_server: listening on http://{args.host}:{args.port}/health", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
