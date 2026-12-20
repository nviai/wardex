# SPDX-License-Identifier: Apache-2.0
"""Codex gateway: forward Codex's own ChatGPT-login traffic to the Codex
backend, and (auto) retry on a local model when the plan's quota runs out.

``wardex codex --route auto`` starts Codex with a ``-c`` provider whose
``base_url`` is ``<server>/gateway/codex`` and ``requires_openai_auth =
true``, so Codex keeps signing requests with its own ChatGPT login
(``Authorization`` and ``chatgpt-account-id``). The gateway forwards those
headers unchanged; it never reads, logs or stores them.

When the plan is used up (a 429 ``usage_limit_reached``, or a window at the
switch-early threshold), the same Responses request is sent to Wardex's own
``/v1/responses`` with the local model, after dropping what only OpenAI can
read (encrypted reasoning). After the reset time, requests go to the cloud
again. There is no API-key step for Codex.
"""

from __future__ import annotations

import collections
import gzip
import json
import logging
import threading
import time
import zlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from .codex_quota import CodexQuotaTracker
from .injection import GatewayInjection
from .privacy import Active, GatewayPrivacy
from .service import _DROP_REQUEST, _DROP_RESPONSE, GatewayEvent, estimate_tokens

logger = logging.getLogger(__name__)

# The backend Codex uses with a ChatGPT login (codex-rs model provider info).
CODEX_UPSTREAM = "https://chatgpt.com/backend-api/codex"
CODEX_ROUTES = ("codex", "local", "auto")
_INCLUDE_CLOUD_ONLY = ("reasoning.encrypted_content",)
# Freeform ("custom") tools become a function with one string argument.
_CUSTOM_ARG = "input"
# Items only OpenAI can read (encrypted history from remote compaction).
_CLOUD_ONLY_ITEMS = (
    "compaction", "compaction_summary", "context_compaction", "compaction_trigger",
)  # fmt: skip


def openai_error(status: int, message: str, kind: str = "server_error") -> JSONResponse:
    return JSONResponse(
        {"error": {"type": kind, "code": kind, "message": message}},
        status_code=status,
    )


@dataclass
class CodexRouteConfig:
    mode: str = "codex"
    local_model: str | None = None
    proactive_threshold: float = 0.95
    upstream_url: str = CODEX_UPSTREAM


def decode_body(raw: bytes, encoding: str | None) -> bytes:
    """The request body as JSON bytes; Codex may compress what it sends."""
    encoding = (encoding or "").strip().lower()
    if not encoding or encoding == "identity":
        return raw
    if encoding == "gzip":
        return gzip.decompress(raw)
    if encoding == "deflate":
        return zlib.decompress(raw)
    if encoding == "zstd":
        try:
            import zstandard
        except ImportError as exc:
            raise ValueError("zstd request bodies need the zstandard package") from exc
        return zstandard.ZstdDecompressor().decompressobj().decompress(raw)
    raise ValueError(f"unsupported content-encoding {encoding}")


def _custom_tool_as_function(tool: dict[str, Any]) -> dict[str, Any]:
    description = tool.get("description") or ""
    fmt = tool.get("format")
    if isinstance(fmt, dict) and fmt.get("definition"):
        description += (
            f"\n\nThe `{_CUSTOM_ARG}` argument is raw text in this "
            f"{fmt.get('syntax') or 'grammar'} format:\n{fmt['definition']}"
        )
    return {
        "type": "function",
        "name": tool.get("name"),
        "description": description.strip(),
        "parameters": {
            "type": "object",
            "properties": {_CUSTOM_ARG: {"type": "string"}},
            "required": [_CUSTOM_ARG],
            "additionalProperties": False,
        },
    }


def to_local_responses_body(body: dict[str, Any], model: str) -> dict[str, Any]:
    """Responses request for a local model.

    New model id; encrypted reasoning dropped (only OpenAI can read it; the
    reasoning summary is kept); freeform ``custom`` tools and their calls
    rewritten as function tools with a single ``input`` string, which is
    the form Wardex's Responses endpoint serves.
    """
    local = dict(body)
    local["model"] = model
    include = [i for i in body.get("include") or [] if i not in _INCLUDE_CLOUD_ONLY]
    if include:
        local["include"] = include
    else:
        local.pop("include", None)

    items = body.get("input")
    if isinstance(items, list):
        converted = []
        for item in items:
            if not isinstance(item, dict):
                converted.append(item)
                continue
            kind = item.get("type")
            if kind in _CLOUD_ONLY_ITEMS:
                continue
            if kind == "reasoning":
                item = {k: v for k, v in item.items() if k != "encrypted_content"}
                if not item.get("summary") and not item.get("content"):
                    continue  # nothing readable left
            elif kind == "custom_tool_call":
                item = {
                    "type": "function_call",
                    "call_id": item.get("call_id"),
                    "name": item.get("name"),
                    "arguments": json.dumps({_CUSTOM_ARG: item.get("input") or ""}),
                    **{k: item[k] for k in ("id", "namespace") if item.get(k)},
                }
            elif kind == "custom_tool_call_output":
                item = {
                    "type": "function_call_output",
                    "call_id": item.get("call_id"),
                    "output": item.get("output"),
                }
            converted.append(item)
        local["input"] = converted

    tools = body.get("tools")
    if isinstance(tools, list):
        local["tools"] = [
            _custom_tool_as_function(t)
            if isinstance(t, dict) and t.get("type") == "custom"
            else t
            for t in tools
        ]
    return local


def custom_tool_names(body: dict[str, Any] | None) -> set[str]:
    return {
        t["name"]
        for t in (body or {}).get("tools") or []
        if isinstance(t, dict) and t.get("type") == "custom" and t.get("name")
    }


def _as_custom_call(item: dict[str, Any]) -> dict[str, Any]:
    """A local ``function_call`` for a freeform tool, as the
    ``custom_tool_call`` Codex expects (its apply_patch handler accepts only
    that kind: codex-rs/core/src/tools/handlers/apply_patch.rs)."""
    arguments = item.get("arguments") or ""
    try:
        parsed = json.loads(arguments) if arguments else {}
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        text = parsed.get(_CUSTOM_ARG)
        text = text if isinstance(text, str) else ("" if not parsed else arguments)
    else:
        text = arguments
    out = {
        "type": "custom_tool_call",
        "id": item.get("id"),
        "call_id": item.get("call_id"),
        "name": item.get("name"),
        "input": text,
    }
    for key in ("status", "namespace"):
        if item.get(key):
            out[key] = item[key]
    return out


class CustomCallRestorer:
    """Rewrite a local Responses answer so freeform tool calls come back as
    ``custom_tool_call`` items (the reverse of ``to_local_responses_body``)."""

    def __init__(self, names: set[str]):
        self.names = names
        self.ids: set[str] = set()

    def item(self, item: Any) -> Any:
        if (
            isinstance(item, dict)
            and item.get("type") == "function_call"
            and item.get("name") in self.names
        ):
            if item.get("id"):
                self.ids.add(item["id"])
            return _as_custom_call(item)
        return item

    def response(self, response: Any) -> Any:
        if isinstance(response, dict) and isinstance(response.get("output"), list):
            response = {
                **response,
                "output": [self.item(i) for i in response["output"]],
            }
        return response

    def event(self, data: dict[str, Any]) -> dict[str, Any] | None:
        """One SSE event payload; None drops it."""
        kind = data.get("type")
        if kind in ("response.output_item.added", "response.output_item.done"):
            return {**data, "item": self.item(data.get("item"))}
        if kind in (
            "response.function_call_arguments.delta",
            "response.function_call_arguments.done",
        ):
            # Codex takes the call from output_item.done.
            return None if data.get("item_id") in self.ids else data
        if isinstance(data.get("response"), dict):
            return {**data, "response": self.response(data["response"])}
        return data

    def sse_block(self, block: bytes) -> bytes:
        lines = block.split(b"\n")
        data_lines = [ln[5:].lstrip() for ln in lines if ln.startswith(b"data:")]
        if not data_lines:
            return block + b"\n\n"
        try:
            data = json.loads(b"\n".join(data_lines))
        except ValueError:
            return block + b"\n\n"
        if not isinstance(data, dict):
            return block + b"\n\n"
        rewritten = self.event(data)
        if rewritten is None:
            return b""
        if rewritten == data:
            return block + b"\n\n"
        head = [ln for ln in lines if not ln.startswith(b"data:")]
        return b"\n".join([*head, b"data: " + json.dumps(rewritten).encode()]) + b"\n\n"

    async def json_stream(self, chunks: Any):
        """A non-streaming JSON answer sent with keepalive whitespace first."""
        held = b""
        async for chunk in chunks:
            chunk = chunk.encode() if isinstance(chunk, str) else chunk
            if not held and not chunk.strip():
                yield chunk  # keepalive
                continue
            held += chunk
        try:
            yield json.dumps(self.response(json.loads(held))).encode()
        except ValueError:
            yield held

    async def stream(self, chunks: Any):
        buffer = b""
        async for chunk in chunks:
            buffer += chunk.encode() if isinstance(chunk, str) else chunk
            while b"\n\n" in buffer:
                block, buffer = buffer.split(b"\n\n", 1)
                out = self.sse_block(block)
                if out:
                    yield out
        if buffer.strip():
            yield self.sse_block(buffer.rstrip(b"\n"))


def restore_custom_calls(response: Response, names: set[str]) -> Response:
    if not names:
        return response
    restorer = CustomCallRestorer(names)
    if isinstance(response, StreamingResponse):
        sse = "event-stream" in (response.headers.get("content-type") or "")
        response.body_iterator = (
            restorer.stream(response.body_iterator)
            if sse
            else restorer.json_stream(response.body_iterator)
        )
        if "content-length" in response.headers:
            del response.headers["content-length"]
        return response
    body = getattr(response, "body", None)
    if not body or "json" not in (response.headers.get("content-type") or ""):
        return response
    try:
        data = json.loads(body)
    except ValueError:
        return response
    headers = {
        k: v for k, v in response.headers.items() if k.lower() != "content-length"
    }
    return JSONResponse(
        restorer.response(data), status_code=response.status_code, headers=headers
    )


class CodexGateway:
    def __init__(
        self,
        settings_getter: Callable[[], Any],
        *,
        local_handler: Callable[..., Any] | None = None,
        context_window: Callable[[str], int | None] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        upstream_url: str = CODEX_UPSTREAM,
        hooks_service: Callable[[], Any] | None = None,
    ):
        self._settings = settings_getter
        # S7 pii_mask (Codex hooks cannot rewrite anything; the gateway can).
        self.privacy = GatewayPrivacy(hooks_service, "codex")
        # S6 for Codex lives here: its hooks can't see tool output as content.
        self.injection = GatewayInjection(hooks_service, "codex")
        self._local_handler = local_handler
        self._context_window = context_window
        self._transport = transport
        self._upstream_url = upstream_url
        self._client: httpx.AsyncClient | None = None
        self.quota = CodexQuotaTracker()
        self.counters: collections.Counter[str] = collections.Counter()
        self.events: collections.deque[GatewayEvent] = collections.deque(maxlen=200)
        self._lock = threading.Lock()
        self.last_route: GatewayEvent | None = None
        # The latest request that left the plan, and why (limit or threshold).
        self.last_fallback: GatewayEvent | None = None

    # ---------------------------------------------------------------- setup
    def config(self, headers: Mapping[str, str] | None = None) -> CodexRouteConfig:
        """Server defaults, then the per-session X-Wardex-* headers of the
        provider ``wardex codex`` defines."""
        settings = self._settings()
        integrations = getattr(settings, "integrations", None)
        threshold = getattr(integrations, "codex_proactive_threshold", 0.95)
        mode = getattr(integrations, "codex_route_mode", None)
        cfg = CodexRouteConfig(
            mode=mode if mode in CODEX_ROUTES else "codex",
            local_model=getattr(integrations, "codex_model", None),
            proactive_threshold=(
                float(threshold)
                if isinstance(threshold, (int, float))
                and not isinstance(threshold, bool)
                else 0.95
            ),
            upstream_url=self._upstream_url,
        )
        lower = {k.lower(): v for k, v in (headers or {}).items()}
        mode = lower.get("x-wardex-route", "").strip().lower()
        if mode in CODEX_ROUTES:
            cfg.mode = mode
        if lower.get("x-wardex-local-model", "").strip():
            cfg.local_model = lower["x-wardex-local-model"].strip()
        return cfg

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
            if kind == "fallback" or (
                kind == "local" and detail and detail != "local mode"
            ):
                self.last_fallback = event

    # ---------------------------------------------------------------- entry
    async def responses(self, request: Request, path: str) -> Response:
        raw = await request.body()
        cfg = self.config(request.headers)
        body: dict[str, Any] | None = None
        try:
            parsed = json.loads(
                decode_body(raw, request.headers.get("content-encoding"))
            )
            body = parsed if isinstance(parsed, dict) else None
        except ValueError:
            body = None
        model = (body or {}).get("model")
        model = model if isinstance(model, str) else ""

        if cfg.mode == "local":
            return await self._serve_local(request, body, cfg, "local mode")
        if cfg.mode == "auto":
            blocked = self.quota.blocked(cfg.proactive_threshold)
            if blocked and cfg.local_model:
                return await self._serve_local(request, body, cfg, blocked[1])

        privacy = self.privacy.active()
        # Warn about injected tool output first (on the original text), then
        # hide personal information.
        annotated = await self.injection.annotate_codex(self.injection.active(), body)
        content, rewritten = await self._masked(privacy, raw, annotated)
        if annotated is not body and not rewritten:
            content, rewritten = (
                json.dumps(annotated, ensure_ascii=False).encode("utf-8"),
                True,
            )
        upstream = await self._send(request, path, content, cfg, identity=rewritten)
        if isinstance(upstream, Response):
            return upstream
        self.quota.update(upstream.headers)
        if upstream.status_code == 429:
            body_bytes = await upstream.aread()
            rejection = self.quota.classify_rejection(429, upstream.headers, body_bytes)
            if rejection is not None and cfg.mode == "auto" and cfg.local_model:
                await upstream.aclose()
                self._record("fallback", model, rejection.reason)
                logger.info(
                    "Codex gateway: %s; trying the local model", rejection.reason
                )
                return await self._serve_local(request, body, cfg, rejection.reason)
            self._record("cloud", model, rejection.reason if rejection else "HTTP 429")
            headers = {
                k: v
                for k, v in upstream.headers.items()
                if k.lower() not in _DROP_RESPONSE
            }
            await upstream.aclose()
            return Response(body_bytes, status_code=429, headers=headers)
        self._record("cloud", model)
        return self._relay(upstream, privacy=privacy)

    async def _masked(
        self, privacy: Active | None, raw: bytes, body: dict[str, Any] | None
    ) -> tuple[bytes, bool]:
        """(bytes to send, whether they are a new uncompressed JSON body)."""
        if privacy is None or body is None:
            return raw, False
        masked = await self.privacy.mask_codex(privacy, body)
        if masked is body:
            return raw, False
        return json.dumps(masked, ensure_ascii=False).encode("utf-8"), True

    async def passthrough(self, request: Request, path: str) -> Response:
        """Any other backend call (models, compaction, ...): forward unchanged,
        except that remote compaction (the whole history) is masked too."""
        cfg = self.config(request.headers)
        content, rewritten = await request.body(), False
        if request.method == "POST" and path.rstrip("/").endswith("/responses/compact"):
            privacy = self.privacy.active()
            if privacy is not None:
                try:
                    parsed = json.loads(
                        decode_body(content, request.headers.get("content-encoding"))
                    )
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    content, rewritten = await self._masked(privacy, content, parsed)
        upstream = await self._send(request, path, content, cfg, identity=rewritten)
        if isinstance(upstream, Response):
            return upstream
        self.quota.update(upstream.headers)
        return self._relay(upstream)

    # ---------------------------------------------------------------- cloud
    async def _send(
        self,
        request: Request,
        path: str,
        content: bytes,
        cfg: CodexRouteConfig,
        *,
        identity: bool = False,
    ) -> httpx.Response | Response:
        """``identity``: ``content`` is a rewritten, uncompressed body."""
        headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower() not in _DROP_REQUEST
            and not k.lower().startswith("x-wardex-")
            and not (identity and k.lower() == "content-encoding")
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
            self._record("error", "", type(exc).__name__)
            logger.warning("Codex gateway upstream error: %s", exc)
            return openai_error(
                502, f"Wardex gateway could not reach {cfg.upstream_url}: {exc}"
            )

    def _relay(
        self, upstream: httpx.Response, privacy: Active | None = None
    ) -> Response:
        headers = {
            k: v for k, v in upstream.headers.items() if k.lower() not in _DROP_RESPONSE
        }
        chunks = upstream.aiter_bytes()
        restorer = (
            self.privacy.codex_restorer(privacy) if upstream.status_code < 400 else None
        )
        if restorer is not None:
            # S7: real values back in shown text and apply_patch only.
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
        body: dict[str, Any] | None,
        cfg: CodexRouteConfig,
        why: str,
    ) -> Response:
        model = cfg.local_model
        if not model:
            return openai_error(
                503,
                "Wardex gateway: no local model for Codex. Pass --local-model to "
                "`wardex codex` or pick one in Wardex (Integrations → Codex).",
            )
        if body is None:
            return openai_error(
                400,
                "Wardex gateway: the request body could not be read for the local model",
                "invalid_request_error",
            )
        if self._local_handler is None:
            return openai_error(503, "Wardex gateway: local serving is unavailable")
        local_body = to_local_responses_body(body, model)
        window = self._context_window(model) if self._context_window else None
        needed = estimate_tokens(local_body)
        if window and needed > window:
            detail = (
                f"{why + '. ' if why else ''}This conversation (~{needed:,} tokens) does "
                f"not fit local model {model} ({window:,} tokens). Run /compact or "
                "wait for the ChatGPT quota to reset."
            )
            self._record("error", model, detail)
            return openai_error(
                400, f"Wardex gateway: {detail}", "context_length_exceeded"
            )
        self._record("local", model, why)
        try:
            answer = await self._local_handler(local_body, request)
            return restore_custom_calls(answer, custom_tool_names(body))
        except Exception as exc:  # noqa: BLE001 - surface as an API error
            status = getattr(exc, "status_code", 500)
            detail = getattr(exc, "detail", None) or str(exc)
            self._record("error", model, str(detail))
            return openai_error(status, f"Wardex gateway (local {model}): {detail}")

    # ---------------------------------------------------------------- status
    def status(self) -> dict[str, Any]:
        cfg = self.config()
        with self._lock:
            return {
                "config": {
                    "mode": cfg.mode,
                    "local_model": cfg.local_model,
                    "proactive_threshold": cfg.proactive_threshold,
                    "upstream_url": cfg.upstream_url,
                },
                "quota": self.quota.snapshot(),
                "counters": dict(self.counters),
                "last_route": self.last_route.to_dict() if self.last_route else None,
                "last_fallback": (
                    self.last_fallback.to_dict() if self.last_fallback else None
                ),
                "events": [e.to_dict() for e in list(self.events)[-50:]],
            }
