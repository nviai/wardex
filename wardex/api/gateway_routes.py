# SPDX-License-Identifier: Apache-2.0
"""
Hybrid Claude gateway. Point Claude Code at ``<server>/gateway/claude``:

- POST /gateway/claude/v1/messages              Routed: Claude, local or fallback
- POST /gateway/claude/v1/messages/count_tokens Claude, or local in local mode
- *    /gateway/claude/{path}                    Forwarded to Anthropic unchanged
- GET  /admin/api/gateway                        Config, quota, routing events (admin)
- PUT  /admin/api/gateway                        Update the gateway settings (admin)
- GET  /admin/api/gateway/codex                  Codex status and login hint (admin)
- PUT  /admin/api/gateway/codex                  Codex route, local model, threshold

Codex (``wardex codex --route auto``) points a ``-c`` model provider at
``<server>/gateway/codex``:

- POST /gateway/codex/responses                  Routed: ChatGPT plan, or local
- *    /gateway/codex/{path}                     Forwarded to the Codex backend

``Authorization`` belongs to Claude Code's own login and is forwarded as is,
so the Wardex key travels in ``X-Wardex-Key`` (set through
``ANTHROPIC_CUSTOM_HEADERS`` by ``wardex claude``).

The optional Anthropic API key (``anthropic_api_key``) is write-only here:
PUT sets or clears it, GET only says whether one is configured and its last
four characters.
"""

from typing import Annotated, Any

from fastapi import APIRouter, Body, HTTPException, Request

router = APIRouter(prefix="/gateway/claude", tags=["gateway"])
codex_router = APIRouter(prefix="/gateway/codex", tags=["gateway"])
admin_router = APIRouter(prefix="/admin/api/gateway", tags=["gateway"])

_get_gateway = None
_get_settings = None
_get_codex_gateway = None


def set_getters(gateway_getter, settings_getter, codex_getter=None):
    global _get_gateway, _get_settings, _get_codex_gateway
    _get_gateway = gateway_getter
    _get_settings = settings_getter
    _get_codex_gateway = codex_getter


def _gateway():
    gateway = _get_gateway() if _get_gateway else None
    if gateway is None:
        raise HTTPException(status_code=503, detail="Claude gateway is unavailable")
    return gateway


def _codex_gateway():
    gateway = _get_codex_gateway() if _get_codex_gateway else None
    if gateway is None:
        raise HTTPException(status_code=503, detail="Codex gateway is unavailable")
    return gateway


@router.post("/v1/messages/count_tokens")
async def gateway_count_tokens(request: Request):
    return await _gateway().count_tokens(request, "/v1/messages/count_tokens")


@router.post("/v1/messages")
async def gateway_messages(request: Request):
    return await _gateway().messages(request, "/v1/messages")


@router.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def gateway_passthrough(path: str, request: Request):
    return await _gateway().passthrough(request, "/" + path)


@codex_router.post("/responses")
async def codex_responses(request: Request):
    return await _codex_gateway().responses(request, "/responses")


@codex_router.api_route(
    "/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"]
)
async def codex_passthrough(path: str, request: Request):
    return await _codex_gateway().passthrough(request, "/" + path)


# ---------------------------------------------------------------- admin

_EDITABLE = (
    "route_mode",
    "fallback_chain",
    "local_model",
    "small_tasks_local",
    "proactive_threshold",
    "upstream_url",
    "api_key_fallback",
    "api_key_daily_token_limit",
)
_KEY_FIELD = "anthropic_api_key"


def _validated_key(value: Any) -> str | None:
    """New key from a PUT: "" or null clears it. Errors never echo the value."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(
            status_code=422, detail="anthropic_api_key must be a string"
        )
    key = value.strip()
    if not key:
        return None
    if len(key) > 512 or any(c.isspace() or ord(c) < 32 for c in key):
        raise HTTPException(
            status_code=422, detail="anthropic_api_key is not a valid API key"
        )
    if key.startswith("sk-ant-oat"):
        raise HTTPException(
            status_code=422,
            detail="That is a Claude login token, not a Console API key "
            "(console.anthropic.com → API keys)",
        )
    return key


_login_cache: dict[str, Any] = {"at": 0.0, "value": None}


def _claude_login() -> dict[str, Any]:
    """Signed-in state for the app, cached briefly (the check spawns claude)."""
    import time

    from ..gateway.cli import claude_auth_status, find_claude

    now = time.monotonic()
    if now - _login_cache["at"] > 30 or _login_cache["value"] is None:
        status = claude_auth_status()
        _login_cache["value"] = {
            "installed": find_claude() is not None,
            "logged_in": bool(status and status.get("loggedIn")),
            "auth_method": (status or {}).get("authMethod"),
        }
        _login_cache["at"] = now
    return _login_cache["value"]


def _codex_login() -> dict[str, Any]:
    """Whether Codex is installed and has a saved login file. Codex can keep
    the login in the keychain instead, so logged_in False is only a hint."""
    import shutil

    from ..gateway.cli import codex_logged_in

    return {
        "installed": shutil.which("codex") is not None,
        "logged_in": codex_logged_in(),
    }


def _codex_status() -> dict[str, Any]:
    return {**_codex_gateway().status(), "codex_login": _codex_login()}


def _status_with_login() -> dict[str, Any]:
    status = {**_gateway().status(), "claude_login": _claude_login()}
    codex = _get_codex_gateway() if _get_codex_gateway else None
    if codex is not None:
        status["codex"] = _codex_status()
    return status


@admin_router.get("")
def get_gateway(refresh_login: bool = False) -> dict[str, Any]:
    if refresh_login:
        _login_cache["value"] = None
    return _status_with_login()


@admin_router.put("")
def put_gateway(payload: Annotated[Any, Body()] = None) -> dict[str, Any]:
    from ..settings import ClaudeCodeSettings

    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="Expected a settings object")
    settings = _get_settings() if _get_settings else None
    if settings is None:
        raise HTTPException(status_code=503, detail="Server settings are unavailable")
    current = settings.claude_code.to_dict()
    merged = {**current, **{k: v for k, v in payload.items() if k in _EDITABLE}}
    if _KEY_FIELD in payload:
        merged[_KEY_FIELD] = _validated_key(payload[_KEY_FIELD])
    updated = ClaudeCodeSettings.from_dict(merged)
    if updated.route_mode is not None:
        # Keep the legacy mode in step so `wardex launch claude` agrees.
        updated.mode = "local" if updated.route_mode == "local" else "cloud"
    settings.claude_code = updated
    settings.save()
    return _status_with_login()


# ---------------------------------------------------------------- codex admin


@admin_router.get("/codex")
def get_codex_gateway() -> dict[str, Any]:
    return _codex_status()


@admin_router.put("/codex")
def put_codex_gateway(payload: Annotated[Any, Body()] = None) -> dict[str, Any]:
    """``route_mode`` (codex | local | auto), ``local_model`` ("" or null
    clears it) and ``proactive_threshold`` (0.5-1.0), stored under
    ``integrations`` as ``codex_route_mode``, ``codex_model`` and
    ``codex_proactive_threshold``."""
    from ..settings import CODEX_ROUTE_MODES, _clamp_threshold

    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="Expected a settings object")
    settings = _get_settings() if _get_settings else None
    if settings is None:
        raise HTTPException(status_code=503, detail="Server settings are unavailable")
    integrations = settings.integrations
    if "route_mode" in payload:
        mode = payload["route_mode"]
        if mode is not None and mode not in CODEX_ROUTE_MODES:
            raise HTTPException(
                status_code=422,
                detail=f"route_mode must be one of {', '.join(CODEX_ROUTE_MODES)}",
            )
        integrations.codex_route_mode = mode
    if "local_model" in payload:
        model = payload["local_model"]
        if model is not None and not isinstance(model, str):
            raise HTTPException(status_code=422, detail="local_model must be a string")
        integrations.codex_model = (model or "").strip() or None
    if "proactive_threshold" in payload:
        value = payload["proactive_threshold"]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise HTTPException(
                status_code=422, detail="proactive_threshold must be a number"
            )
        integrations.codex_proactive_threshold = _clamp_threshold(value)
    settings.save()
    return _codex_status()
