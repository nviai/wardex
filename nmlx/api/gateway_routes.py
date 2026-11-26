# SPDX-License-Identifier: Apache-2.0
"""
Hybrid Claude gateway. Point Claude Code at ``<server>/gateway/claude``:

- POST /gateway/claude/v1/messages              Routed: Claude, local or fallback
- POST /gateway/claude/v1/messages/count_tokens Claude, or local in local mode
- *    /gateway/claude/{path}                    Forwarded to Anthropic unchanged
- GET  /admin/api/gateway                        Config, quota, routing events (admin)
- PUT  /admin/api/gateway                        Update the gateway settings (admin)

``Authorization`` belongs to Claude Code's own login and is forwarded as is,
so the nMLX key travels in ``X-NMLX-Key`` (set through
``ANTHROPIC_CUSTOM_HEADERS`` by ``nmlx claude``).
"""

from typing import Annotated, Any

from fastapi import APIRouter, Body, HTTPException, Request

router = APIRouter(prefix="/gateway/claude", tags=["gateway"])
admin_router = APIRouter(prefix="/admin/api/gateway", tags=["gateway"])

_get_gateway = None
_get_settings = None


def set_getters(gateway_getter, settings_getter):
    global _get_gateway, _get_settings
    _get_gateway = gateway_getter
    _get_settings = settings_getter


def _gateway():
    gateway = _get_gateway() if _get_gateway else None
    if gateway is None:
        raise HTTPException(status_code=503, detail="Claude gateway is unavailable")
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


# ---------------------------------------------------------------- admin

_EDITABLE = (
    "route_mode",
    "fallback_chain",
    "local_model",
    "small_tasks_local",
    "proactive_threshold",
    "upstream_url",
)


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


def _status_with_login() -> dict[str, Any]:
    return {**_gateway().status(), "claude_login": _claude_login()}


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
    updated = ClaudeCodeSettings.from_dict(merged)
    if updated.route_mode is not None:
        # Keep the legacy mode in step so `nmlx launch claude` agrees.
        updated.mode = "local" if updated.route_mode == "local" else "cloud"
    settings.claude_code = updated
    settings.save()
    return _status_with_login()
