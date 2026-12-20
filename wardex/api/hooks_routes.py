# SPDX-License-Identifier: Apache-2.0
"""
Agent hook endpoints for Claude Code and Codex.

- POST /v1/hooks/{agent}/{event} - Run one lifecycle hook event
- GET  /v1/hooks/stats           - Local effectiveness metrics
- GET  /v1/hooks/samples         - Stored redacted samples (store_samples)
- POST /v1/hooks/flag            - Record a "wrong decision" / "helpful" verdict

``agent`` is ``claude`` or ``codex``; ``event`` is a slug such as
``pre-tool-use`` or the event name itself. The handler always answers 200:
an empty JSON object means "no opinion", so a broken hook never blocks work.
Requests from the command shims (``wardex-hook``, ``wardex hook``) send
``?transport=command``.

The event route lives on ``event_router`` so it can accept the hook token
(``X-Wardex-Hook-Token``, see ``agent_hooks.config``) as well as the inference
API key: installed http hooks carry that token, not the API key.
"""

import hmac
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from ..agent_hooks import AGENT_ALIASES, AgentHooksService, normalize_event
from ..agent_hooks.config import HOOK_TOKEN_HEADER, HOOKS_DISABLE_HEADER

router = APIRouter(prefix="/v1/hooks", tags=["hooks"])
event_router = APIRouter(prefix="/v1/hooks", tags=["hooks"])
_bearer = HTTPBearer(auto_error=False)

_get_service = None


def set_service_getter(getter):
    """Set the callable returning the live AgentHooksService (or None)."""
    global _get_service
    _get_service = getter


def _service() -> AgentHooksService:
    service = _get_service() if _get_service else None
    if service is None:
        raise HTTPException(status_code=503, detail="Agent hooks are unavailable")
    return service


def _stats(days: Annotated[int, Query(ge=1, le=400)] = 7) -> dict[str, Any]:
    return _service().stats(days)


def _samples(
    feature: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> dict[str, Any]:
    return _service().samples(feature or None, limit)


def _flag(payload: Annotated[Any, Body()] = None) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="Expected a flag object")
    sample_id = payload.get("sample_id")
    if sample_id is not None and (
        not isinstance(sample_id, int) or isinstance(sample_id, bool)
    ):
        raise HTTPException(status_code=422, detail="sample_id must be an integer")
    try:
        return _service().flag(
            payload.get("feature"),
            payload.get("kind"),
            payload.get("agent"),
            sample_id=sample_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# Sync handlers: FastAPI runs them in its threadpool, keeping SQLite writes
# and os.stat calls off the event loop. Registered before /{agent}/{event}.
router.add_api_route("/stats", _stats, methods=["GET"])
router.add_api_route("/samples", _samples, methods=["GET"])
router.add_api_route("/flag", _flag, methods=["POST"])


def hook_auth(fallback):
    """Dependency: a valid hook token, else ``fallback`` (the API key check)."""

    async def verify(
        request: Request,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    ) -> bool:
        supplied = request.headers.get(HOOK_TOKEN_HEADER)
        if supplied:
            service = _get_service() if _get_service else None
            expected = service.hook_token() if service is not None else None
            if expected and hmac.compare_digest(
                supplied.encode("utf-8"), expected.encode("utf-8")
            ):
                return True
        return await fallback(request, credentials)

    return verify


@event_router.post("/{agent}/{event}")
def run_hook(
    request: Request,
    agent: str,
    event: str,
    payload: Annotated[Any, Body()] = None,
    transport: Annotated[str, Query(pattern="^(http|command)$")] = "http",
) -> dict[str, Any]:
    agent_key = AGENT_ALIASES.get(agent.lower())
    event_name = normalize_event(event)
    if agent_key is None or event_name is None:
        raise HTTPException(status_code=404, detail="Unknown agent or hook event")
    # WARDEX_HOOKS_DISABLE in the agent's environment, forwarded by http hooks.
    disabled = (request.headers.get(HOOKS_DISABLE_HEADER) or "").strip().lower()
    if disabled in {"1", "true", "yes", "on"}:
        return {}
    if not isinstance(payload, dict):
        return {}
    # The payload's own event name wins when the URL slug disagrees.
    payload_event = payload.get("hook_event_name")
    if isinstance(payload_event, str) and normalize_event(payload_event):
        event_name = normalize_event(payload_event)
    return _service().handle(agent_key, event_name, payload, transport=transport)


# --------------------------------------------------------------------------
# Admin API for the macOS app / dashboard (session or API key via require_admin)
# --------------------------------------------------------------------------

admin_router = APIRouter(prefix="/admin/api/agent-hooks", tags=["hooks"])

_AGENTS = ("claude", "codex")


def _agent_or_404(agent: str) -> str:
    if agent not in _AGENTS:
        raise HTTPException(status_code=404, detail="Unknown agent")
    return agent


def _runtime(service: AgentHooksService):
    """Install target for this server: its own base path, not the CLI's."""
    from ..agent_hooks import install

    try:
        return install.Runtime.load(service.base_path)
    except Exception:  # noqa: BLE001 - fall back to the default resolution
        return None


def _snapshot(service: AgentHooksService) -> dict[str, Any]:
    from ..agent_hooks import install
    from ..agent_hooks.config import (
        FEATURE_ACTIONS,
        FEATURE_DEFAULTS,
        pause_info,
        project_file_status,
        recommended_modes,
    )

    settings = service.settings()
    runtime = _runtime(service)
    return {
        "settings": settings.to_dict(),
        # Trusted .wardex/hooks.toml files with state trusted|modified|missing.
        "project_files": project_file_status(settings.trusted_project_files),
        "defaults": FEATURE_DEFAULTS,
        # What "Reset to recommended" sets (POST /reset-modes), and the
        # global modes that currently differ from it.
        "recommended_modes": recommended_modes(),
        "modes_off_recommended": settings.modes_off_recommended(),
        "actions": {k: list(v) for k, v in FEATURE_ACTIONS.items()},
        "agents": {agent: install.status(agent, runtime) for agent in _AGENTS},
        "settings_path": str(service.settings_file),
        # Kill switch marker (<base>/agent_hooks.paused), written by the app's
        # menu bar or `wardex hooks pause`; not part of agent_hooks.json.
        "pause": pause_info(service.base_path),
        # Chat models loaded now (smallest first): the choices for the
        # local-model tier's model. Empty "model" means the first of them.
        "llm_models": service.llm.models(),
    }


@admin_router.get("")
def get_agent_hooks() -> dict[str, Any]:
    return _snapshot(_service())


@admin_router.put("")
def put_agent_hooks(payload: Annotated[Any, Body()] = None) -> dict[str, Any]:
    from ..agent_hooks.config import AgentHooksSettings, save_hooks_settings

    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="Expected a settings object")
    service = _service()
    before = service.settings().fail_policy
    saved = AgentHooksSettings.from_dict(payload)
    save_hooks_settings(service.base_path, saved)
    if saved.fail_policy != before:
        # Claude Code uses http hooks only under fail policy "open".
        from ..agent_hooks import install

        runtime = _runtime(service)
        if runtime is not None:
            install.refresh_installed(runtime)
    return _snapshot(service)


@admin_router.post("/reset-modes")
def reset_agent_hook_modes() -> dict[str, Any]:
    """Every global feature mode back to its recommended mode; nothing else
    (master switch, knobs, projects, token, install state) changes."""
    from ..agent_hooks.config import reset_hooks_modes

    service = _service()
    reset_hooks_modes(service.base_path)
    return _snapshot(service)


@admin_router.post("/pause")
def pause_agent_hooks(payload: Annotated[Any, Body()] = None) -> dict[str, Any]:
    """Set or clear the kill switch marker, as the menu bar and
    ``wardex hooks pause`` / ``resume`` do. Settings are not touched."""
    from ..agent_hooks.config import set_hooks_paused

    paused = payload.get("paused") if isinstance(payload, dict) else None
    if not isinstance(paused, bool):
        raise HTTPException(status_code=422, detail="Expected {\"paused\": true|false}")
    service = _service()
    try:
        set_hooks_paused(service.base_path, paused, by="web")
    except OSError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _snapshot(service)


admin_router.add_api_route("/stats", _stats, methods=["GET"])
admin_router.add_api_route("/samples", _samples, methods=["GET"])
admin_router.add_api_route("/flag", _flag, methods=["POST"])


@admin_router.post("/install/{agent}")
def install_agent_hooks(agent: str) -> dict[str, Any]:
    from ..agent_hooks import install

    agent = _agent_or_404(agent)
    service = _service()
    try:
        install.install(agent, _runtime(service))
    except (install.InstallError, OSError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _snapshot(service)


@admin_router.post("/uninstall/{agent}")
def uninstall_agent_hooks(agent: str) -> dict[str, Any]:
    from ..agent_hooks import install

    try:
        install.uninstall(_agent_or_404(agent), _runtime(_service()))
    except (install.InstallError, OSError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _snapshot(_service())
