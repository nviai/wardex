# SPDX-License-Identifier: Apache-2.0
"""Claude gateway: forward Claude Code's own traffic to Anthropic, or serve it
with a local model, and fall back when the subscription runs out of quota.

Wardex never stores or reads the user's credentials. Claude Code keeps its own
claude.ai login; with only ``ANTHROPIC_BASE_URL`` pointed here, it sends that
login as ``Authorization`` and the gateway forwards it unchanged (Claude Code
docs, "LLM gateway": gateways must forward ``Authorization`` and the OAuth
capability in ``anthropic-beta``).

The one exception is the opt-in API-key fallback (auto only): when the
subscription is out of quota, the same request is retried on the Anthropic
API with the user's Console key (``x-api-key``, pay per token) before it goes
local. That key is the user's own server setting, not the Claude login; it is
never logged or returned by the status API.
"""

from __future__ import annotations

import collections
import json
import logging
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from .billing import ApiKeyUsage, key_hint, tap_usage
from .privacy import Active, GatewayPrivacy
from .quota import QuotaTracker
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
# Answers from the API key that mean "this key can't serve now": move on to
# local instead of handing Claude Code an error it can't fix by retrying.
_API_KEY_UNUSABLE = (401, 402, 403, 429, 529)
USAGE_FILE = "gateway-api-key-usage.json"


@dataclass
class GatewayEvent:
    at: float
    kind: str  # "cloud" | "api_key" | "local" | "fallback" | "error"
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


def api_key_headers(headers: Mapping[str, str], key: str) -> dict[str, str]:
    """Swap Claude Code's OAuth login for the Console API key.

    Drops ``Authorization`` and the OAuth-only ``oauth-*`` capability flags in
    ``anthropic-beta`` (the API rejects OAuth flags with a key); every other
    beta flag and header is kept.
    """
    out = {
        k: v
        for k, v in headers.items()
        if k.lower() not in ("authorization", "x-api-key", "anthropic-beta")
    }
    betas = [
        flag.strip()
        for name, value in headers.items()
        if name.lower() == "anthropic-beta"
        for flag in value.split(",")
        if flag.strip() and not flag.strip().lower().startswith("oauth-")
    ]
    if betas:
        out["anthropic-beta"] = ",".join(betas)
    out["x-api-key"] = key
    return out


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
        hooks_service: Callable[[], Any] | None = None,
    ):
        self._settings = settings_getter
        self._local_handler = local_handler
        self._local_count_handler = local_count_handler
        # S7 pii_mask: the agent hooks service owns the settings and the
        # PrivacyGuard, so tags match the ones hooks put in tool results.
        self.privacy = GatewayPrivacy(hooks_service, "claude_code")
        self._context_window = context_window
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self.quota = QuotaTracker()
        self.counters: collections.Counter[str] = collections.Counter()
        self.events: collections.deque[GatewayEvent] = collections.deque(maxlen=200)
        self._lock = threading.Lock()
        self.last_route: GatewayEvent | None = None
        self._api_usage: ApiKeyUsage | None = None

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

    @property
    def api_usage(self) -> ApiKeyUsage:
        """API-key usage, kept next to settings.json when there is one."""
        if self._api_usage is None:
            base = getattr(self._settings(), "base_path", None)
            self._api_usage = ApiKeyUsage(Path(base) / USAGE_FILE if base else None)
        return self._api_usage

    def _record(self, kind: str, model: str, detail: str = "") -> None:
        event = GatewayEvent(time.time(), kind, model, detail)
        with self._lock:
            self.counters[kind] += 1
            self.events.append(event)
            if kind in ("cloud", "api_key", "local"):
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
        budget_block = (
            self.api_usage.blocked(cfg.api_key_daily_token_limit)
            if cfg.api_key_usable
            else None
        )
        targets = plan_targets(cfg, requested, self.quota, api_key_blocked=budget_block)
        if not targets:
            return anthropic_error(
                503,
                "Wardex gateway: no route for this request. Pick a local model in "
                "Wardex (Integrations → Claude Code) or switch to Claude mode.",
                "overloaded_error",
            )

        # (status, body, headers, reason) of the last answer we moved past.
        last_failure: tuple[int, bytes, dict[str, str], str] | None = None
        # S7: masked once, on the first target that leaves the machine.
        privacy = self.privacy.active()
        cloud_body: dict[str, Any] | None = None
        for index, target in enumerate(targets):
            if target.kind == "local":
                # This request's own rejection says more than the plan's guess.
                why = (last_failure[3] if last_failure else "") or target.reason
                if budget_block:
                    why = f"{why}; {budget_block}" if why else budget_block
                return await self._serve_local(request, body, target, path, why)
            if cloud_body is None:
                cloud_body = await self.privacy.mask_claude(privacy, body)
            send_raw = (
                raw
                if target.model == requested and cloud_body is body
                else json.dumps({**cloud_body, "model": target.model}).encode("utf-8")
            )
            if target.kind == "api_key":
                why = (last_failure[3] if last_failure else "") or target.reason
                served = await self._serve_api_key(
                    request, path, send_raw, cfg, target, why,
                    has_next=index + 1 < len(targets), privacy=privacy,
                )  # fmt: skip
                if isinstance(served, tuple):
                    last_failure = served
                    continue
                return served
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
                    last_failure = (
                        upstream.status_code,
                        body_bytes,
                        dict(upstream.headers),
                        rejection.reason,
                    )
                    continue
            self._record("cloud", target.model, target.reason)
            return self._relay(upstream, privacy=privacy)

        status, body_bytes, headers, _ = last_failure  # type: ignore[misc]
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
        raw = await self._masked_raw(raw)
        upstream = await self._send(request, path, raw, cfg)
        if isinstance(upstream, Response):
            return upstream
        return self._relay(upstream)

    async def _masked_raw(self, raw: bytes) -> bytes:
        """count_tokens: masked like the request it counts, so counts match."""
        privacy = self.privacy.active()
        if privacy is None or not privacy.masks:
            return raw
        try:
            body = json.loads(raw)
        except ValueError:
            return raw
        if not isinstance(body, dict):
            return raw
        masked = await self.privacy.mask_claude(privacy, body)
        return raw if masked is body else json.dumps(masked).encode("utf-8")

    async def passthrough(self, request: Request, path: str) -> Response:
        """Any other API call (models list, beta endpoints): forward unchanged."""
        upstream = await self._send(
            request, path, await request.body(), self.config(request.headers)
        )
        if isinstance(upstream, Response):
            return upstream
        self.quota.update(upstream.headers)
        return self._relay(upstream)

    # ---------------------------------------------------------------- api key
    async def _serve_api_key(
        self,
        request: Request,
        path: str,
        content: bytes,
        cfg: RouteConfig,
        target: Target,
        why: str,
        *,
        has_next: bool,
        privacy: Active | None = None,
    ) -> Response | tuple[int, bytes, dict[str, str], str]:
        """Send on the API key. A Response to return, or a failure tuple when
        the key can't serve and a later target (local) should be tried."""
        upstream = await self._send(request, path, content, cfg, api_key=cfg.api_key)
        if isinstance(upstream, Response):
            return upstream
        ok = upstream.status_code < 400
        self.api_usage.record_request(ok)
        if not ok:
            body_bytes = await upstream.aread()
            unusable = upstream.status_code in _API_KEY_UNUSABLE or (
                upstream.status_code == 400 and b"credit balance" in body_bytes.lower()
            )
            detail = f"API key: HTTP {upstream.status_code}"
            if unusable and has_next:
                await upstream.aclose()
                self._record("fallback", target.model, detail)
                logger.info("Claude gateway: %s; trying next route", detail)
                return (
                    upstream.status_code,
                    body_bytes,
                    dict(upstream.headers),
                    f"{why}; {detail}" if why else detail,
                )
            self._record("error", target.model, detail)
            headers = {
                k: v
                for k, v in upstream.headers.items()
                if k.lower() not in _DROP_RESPONSE
            }
            await upstream.aclose()
            return Response(
                body_bytes, status_code=upstream.status_code, headers=headers
            )
        detail = (f"{why} · " if why else "") + "billed to API key"
        self._record("api_key", target.model, detail)
        logger.info(
            "Claude gateway: %s; serving %s on the Anthropic API key (pay per token)",
            why or "subscription unavailable",
            target.model,
        )
        streaming = "text/event-stream" in upstream.headers.get("content-type", "")
        usage = self.api_usage
        return self._relay(
            upstream,
            tap_usage(upstream.aiter_bytes(), streaming, usage.add_usage),
            privacy=privacy,
        )

    # ---------------------------------------------------------------- cloud
    async def _send(
        self,
        request: Request,
        path: str,
        content: bytes,
        cfg: RouteConfig,
        api_key: str | None = None,
    ) -> httpx.Response | Response:
        headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower() not in _DROP_REQUEST and not k.lower().startswith("x-wardex-")
        }
        if api_key:
            headers = api_key_headers(headers, api_key)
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
                502, f"Wardex gateway could not reach {cfg.upstream_url}: {exc}"
            )

    def _relay(
        self,
        upstream: httpx.Response,
        chunks: Any = None,
        privacy: Active | None = None,
    ) -> Response:
        headers = {
            k: v for k, v in upstream.headers.items() if k.lower() not in _DROP_RESPONSE
        }
        chunks = chunks if chunks is not None else upstream.aiter_bytes()
        restorer = (
            self.privacy.claude_restorer(privacy)
            if upstream.status_code < 400
            else None
        )
        if restorer is not None:
            # S7: real values back in shown text and file edits only.
            chunks = restorer.wrap(chunks, upstream.headers.get("content-type", ""))
        return StreamingResponse(
            chunks,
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
            return anthropic_error(503, "Wardex gateway: local serving is unavailable")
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
                400, f"Wardex gateway: {detail}", "invalid_request_error"
            )
        self._record("local", target.model, why)
        try:
            return await self._local_handler(local_body, request)
        except Exception as exc:  # noqa: BLE001 - surface as an API error
            status = getattr(exc, "status_code", 500)
            detail = getattr(exc, "detail", None) or str(exc)
            self._record("error", target.model, str(detail))
            return anthropic_error(
                status, f"Wardex gateway (local {target.model}): {detail}"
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
                    "api_key_fallback": cfg.api_key_fallback,
                    # Never the key itself: whether one is set, where from,
                    # and its last four characters to tell keys apart.
                    "api_key": {
                        "configured": bool(cfg.api_key),
                        "source": cfg.api_key_source,
                        "last4": key_hint(cfg.api_key),
                    },
                    "api_key_daily_token_limit": cfg.api_key_daily_token_limit,
                },
                "quota": self.quota.snapshot(),
                "api_key_usage": self.api_usage.snapshot(cfg.api_key_daily_token_limit),
                "counters": dict(self.counters),
                "last_route": self.last_route.to_dict() if self.last_route else None,
                "events": [e.to_dict() for e in list(self.events)[-50:]],
            }
