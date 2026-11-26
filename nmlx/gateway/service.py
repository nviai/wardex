# SPDX-License-Identifier: Apache-2.0
"""Claude gateway: forward Claude Code's own traffic to Anthropic, or serve it
with a local model, and fall back when the subscription runs out of quota.

nMLX never stores or reads the user's credentials. Claude Code keeps its own
claude.ai login; with only ``ANTHROPIC_BASE_URL`` pointed here, it sends that
login as ``Authorization`` and the gateway forwards it unchanged (Claude Code
docs, "LLM gateway": gateways must forward ``Authorization`` and the OAuth
capability in ``anthropic-beta``).
"""

from __future__ import annotations

import collections
import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from .quota import QuotaTracker, Rejection
from .router import RouteConfig, Target, plan_targets

logger = logging.getLogger(__name__)

# Never forwarded upstream: hop-by-hop, our own headers, and the encoding we
# want to keep as identity so the stream can be relayed byte for byte.
_DROP_REQUEST = {
    "host", "content-length", "connection", "keep-alive", "transfer-encoding",
    "accept-encoding", "upgrade", "proxy-connection", "te", "trailer",
}  # fmt: skip
_DROP_RESPONSE = {
    "content-length", "connection", "keep-alive", "transfer-encoding",
    "content-encoding", "upgrade", "trailer",
}  # fmt: skip
# Fields only Anthropic's API understands; a local model gets them stripped.
_CLOUD_ONLY_FIELDS = ("context_management", "container", "mcp_servers", "betas")
_THINKING_BLOCKS = ("thinking", "redacted_thinking")


@dataclass
class GatewayEvent:
    at: float
    kind: str  # "cloud" | "local" | "fallback" | "error"
    model: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "at": self.at,
            "kind": self.kind,
            "model": self.model,
            "detail": self.detail,
        }


def anthropic_error(status: int, message: str, kind: str = "api_error") -> JSONResponse:
    return JSONResponse(
        {"type": "error", "error": {"type": kind, "message": message}},
        status_code=status,
    )


def to_local_body(body: dict[str, Any], model: str) -> dict[str, Any]:
    """Request body for a local model: new model id, no signed thinking blocks."""
    local = {k: v for k, v in body.items() if k not in _CLOUD_ONLY_FIELDS}
    local["model"] = model
    messages = []
    for message in body.get("messages") or []:
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            kept = [
                b
                for b in content
                if not (isinstance(b, dict) and b.get("type") in _THINKING_BLOCKS)
            ]
            if not kept:
                continue  # an assistant turn that only held thinking
            message = {**message, "content": kept}
        messages.append(message)
    local["messages"] = messages
    return local


def estimate_tokens(body: dict[str, Any]) -> int:
    return len(json.dumps(body, ensure_ascii=False).encode("utf-8")) // 4


class ClaudeGateway:
    def __init__(
        self,
        settings_getter: Callable[[], Any],
        *,
        local_handler: Callable[..., Any] | None = None,
        local_count_handler: Callable[..., Any] | None = None,
        context_window: Callable[[str], int | None] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._settings = settings_getter
        self._local_handler = local_handler
        self._local_count_handler = local_count_handler
        self._context_window = context_window
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self.quota = QuotaTracker()
        self.counters: collections.Counter[str] = collections.Counter()
        self.events: collections.deque[GatewayEvent] = collections.deque(maxlen=200)
        self._lock = threading.Lock()
        self.last_route: GatewayEvent | None = None

    # ---------------------------------------------------------------- setup
    def config(self, headers: Any = None) -> RouteConfig:
        claude_code = getattr(self._settings(), "claude_code", None)
        cfg = RouteConfig.from_settings(claude_code)
        return cfg.with_overrides(headers) if headers is not None else cfg

    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                transport=self._transport,
                timeout=httpx.Timeout(connect=15.0, read=900.0, write=120.0, pool=15.0),
                follow_redirects=False,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _record(self, kind: str, model: str, detail: str = "") -> None:
        event = GatewayEvent(time.time(), kind, model, detail)
        with self._lock:
            self.counters[kind] += 1
            self.events.append(event)
            if kind in ("cloud", "local"):
                self.last_route = event

    # ---------------------------------------------------------------- entry
    async def messages(self, request: Request, path: str) -> Response:
        raw = await request.body()
        try:
            body = json.loads(raw) if raw else {}
        except ValueError:
            return anthropic_error(
                400, "Request body is not valid JSON", "invalid_request_error"
            )
        if not isinstance(body, dict):
            return anthropic_error(
                400, "Request body must be a JSON object", "invalid_request_error"
            )
        cfg = self.config(request.headers)
        requested = body.get("model") if isinstance(body.get("model"), str) else None
        targets = plan_targets(cfg, requested, self.quota)
        if not targets:
            return anthropic_error(
                503,
                "nMLX gateway: no route for this request. Pick a local model in "
                "nMLX (Integrations → Claude Code) or switch to Claude mode.",
                "overloaded_error",
            )

        last_rejection: tuple[int, bytes, dict[str, str], Rejection] | None = None
        for target in targets:
            if target.kind == "local":
                why = target.reason or (
                    last_rejection[3].reason if last_rejection else ""
                )
                return await self._serve_local(request, body, target, path, why)
            send_raw = (
                raw
                if target.model == requested
                else json.dumps({**body, "model": target.model}).encode("utf-8")
            )
            upstream = await self._send(request, path, send_raw, cfg)
            if isinstance(upstream, Response):
                return upstream  # transport failure, already an error response
            self.quota.update(upstream.headers)
            if upstream.status_code == 429:
                rejection = self.quota.classify_rejection(
                    upstream.headers, target.model
                )
                if rejection is not None and cfg.mode == "auto":
                    body_bytes = await upstream.aread()
                    await upstream.aclose()
                    self._record("fallback", target.model, rejection.reason)
                    logger.info(
                        "Claude gateway: %s; trying next route", rejection.reason
                    )
                    last_rejection = (
                        upstream.status_code,
                        body_bytes,
                        dict(upstream.headers),
                        rejection,
                    )
                    continue
            self._record("cloud", target.model, target.reason)
            return self._relay(upstream)

        status, body_bytes, headers, rejection = last_rejection  # type: ignore[misc]
        return Response(
            body_bytes,
            status_code=status,
            headers={
                k: v for k, v in headers.items() if k.lower() not in _DROP_RESPONSE
            },
        )

    async def count_tokens(self, request: Request, path: str) -> Response:
        cfg = self.config(request.headers)
        raw = await request.body()
        if cfg.mode == "local" and self._local_count_handler and cfg.local_model:
            try:
                body = json.loads(raw)
            except ValueError:
                return anthropic_error(
                    400, "Request body is not valid JSON", "invalid_request_error"
                )
            return await self._local_count_handler(to_local_body(body, cfg.local_model))
        upstream = await self._send(request, path, raw, cfg)
        if isinstance(upstream, Response):
            return upstream
        return self._relay(upstream)

    async def passthrough(self, request: Request, path: str) -> Response:
        """Any other API call (models list, beta endpoints): forward unchanged."""
        upstream = await self._send(
            request, path, await request.body(), self.config(request.headers)
        )
        if isinstance(upstream, Response):
            return upstream
        self.quota.update(upstream.headers)
        return self._relay(upstream)

    # ---------------------------------------------------------------- cloud
    async def _send(
        self, request: Request, path: str, content: bytes, cfg: RouteConfig
    ) -> httpx.Response | Response:
        headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower() not in _DROP_REQUEST and not k.lower().startswith("x-nmlx-")
        }
        headers["accept-encoding"] = "identity"
        url = cfg.upstream_url.rstrip("/") + "/" + path.lstrip("/")
        if request.url.query:
            url += "?" + request.url.query
        try:
            outgoing = self.client().build_request(
                request.method, url, headers=headers, content=content
            )
            return await self.client().send(outgoing, stream=True)
        except httpx.HTTPError as exc:
            self._record("error", "", str(exc))
            logger.warning("Claude gateway upstream error: %s", exc)
            return anthropic_error(
                502, f"nMLX gateway could not reach {cfg.upstream_url}: {exc}"
            )

    def _relay(self, upstream: httpx.Response) -> Response:
        headers = {
            k: v for k, v in upstream.headers.items() if k.lower() not in _DROP_RESPONSE
        }
        return StreamingResponse(
            upstream.aiter_bytes(),
            status_code=upstream.status_code,
            headers=headers,
            background=BackgroundTask(upstream.aclose),
        )

    # ---------------------------------------------------------------- local
    async def _serve_local(
        self,
        request: Request,
        body: dict[str, Any],
        target: Target,
        path: str,
        why: str,
    ) -> Response:
        if self._local_handler is None:
            return anthropic_error(503, "nMLX gateway: local serving is unavailable")
        local_body = to_local_body(body, target.model)
        window = self._context_window(target.model) if self._context_window else None
        needed = estimate_tokens(local_body)
        if window and needed > window:
            detail = (
                f"{why + '. ' if why else ''}This conversation (~{needed:,} tokens) does "
                f"not fit local model {target.model} ({window:,} tokens). Run /compact "
                "or wait for the Claude quota to reset."
            )
            self._record("error", target.model, detail)
            return anthropic_error(
                400, f"nMLX gateway: {detail}", "invalid_request_error"
            )
        self._record("local", target.model, why)
        try:
            return await self._local_handler(local_body, request)
        except Exception as exc:  # noqa: BLE001 - surface as an API error
            status = getattr(exc, "status_code", 500)
            detail = getattr(exc, "detail", None) or str(exc)
            self._record("error", target.model, str(detail))
            return anthropic_error(
                status, f"nMLX gateway (local {target.model}): {detail}"
            )

    # ---------------------------------------------------------------- status
    def status(self) -> dict[str, Any]:
        cfg = self.config()
        with self._lock:
            return {
                "config": {
                    "mode": cfg.mode,
                    "fallback_chain": cfg.fallback_chain,
                    "local_model": cfg.local_model,
                    "local_small_model": cfg.local_small_model,
                    "small_tasks_local": cfg.small_tasks_local,
                    "proactive_threshold": cfg.proactive_threshold,
                    "upstream_url": cfg.upstream_url,
                },
                "quota": self.quota.snapshot(),
                "counters": dict(self.counters),
                "last_route": self.last_route.to_dict() if self.last_route else None,
                "events": [e.to_dict() for e in list(self.events)[-50:]],
            }
