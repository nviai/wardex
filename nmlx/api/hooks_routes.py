# SPDX-License-Identifier: Apache-2.0
"""
Agent hook endpoints for Claude Code and Codex.

- POST /v1/hooks/{agent}/{event} - Run one lifecycle hook event
- GET  /v1/hooks/stats           - Local effectiveness metrics + benefit
- GET  /v1/hooks/samples         - Stored redacted samples (store_samples)
- POST /v1/hooks/flag            - Record a "wrong decision" / "helpful" verdict

``agent`` is ``claude`` or ``codex``; ``event`` is a slug such as
``pre-tool-use`` or the event name itself. The handler always answers 200:
an empty JSON object means "no opinion", so a broken hook never blocks work.
Requests from the ``nmlx hook`` CLI shim send ``?transport=command``.
"""

from typing import Annotated, Any

from fastapi import APIRouter, Body, HTTPException, Query

from ..agent_hooks import AGENT_ALIASES, AgentHooksService, normalize_event

router = APIRouter(prefix="/v1/hooks", tags=["hooks"])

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


def _stats(
    days: Annotated[int, Query(ge=1, le=400)] = 7,
    turns_remaining: Annotated[int, Query(ge=0, le=10000)] = 20,
    cache_write_usd_per_mtok: Annotated[float, Query(ge=0, le=1000)] = 5.0,
    cache_read_usd_per_mtok: Annotated[float, Query(ge=0, le=1000)] = 0.20,
    prefill_tok_per_s: Annotated[float, Query(gt=0, le=1e7)] = 3000.0,
) -> dict[str, Any]:
    return _service().stats(
        days,
        turns_remaining=turns_remaining,
        cache_write_usd_per_mtok=cache_write_usd_per_mtok,
        cache_read_usd_per_mtok=cache_read_usd_per_mtok,
        prefill_tok_per_s=prefill_tok_per_s,
    )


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


@router.post("/{agent}/{event}")
def run_hook(
    agent: str,
    event: str,
    payload: Annotated[Any, Body()] = None,
    transport: Annotated[str, Query(pattern="^(http|command)$")] = "http",
) -> dict[str, Any]:
    agent_key = AGENT_ALIASES.get(agent.lower())
    event_name = normalize_event(event)
    if agent_key is None or event_name is None:
        raise HTTPException(status_code=404, detail="Unknown agent or hook event")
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


def _snapshot(service: AgentHooksService) -> dict[str, Any]:
    from ..agent_hooks import install
    from ..agent_hooks.config import (
        FEATURE_ACTIONS,
        FEATURE_DEFAULTS,
        pause_info,
        project_file_status,
    )

    settings = service.settings()
    return {
        "settings": settings.to_dict(),
        # Trusted .nmlx/hooks.toml files with state trusted|modified|missing.
        "project_files": project_file_status(settings.trusted_project_files),
        "defaults": FEATURE_DEFAULTS,
        "actions": {k: list(v) for k, v in FEATURE_ACTIONS.items()},
        "agents": {agent: install.status(agent) for agent in _AGENTS},
        "settings_path": str(service.settings_file),
        # Kill switch marker (<base>/agent_hooks.paused), written by the app's
        # menu bar or `nmlx hooks pause`; not part of agent_hooks.json.
        "pause": pause_info(service.base_path),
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
    save_hooks_settings(service.base_path, AgentHooksSettings.from_dict(payload))
    return _snapshot(service)


admin_router.add_api_route("/stats", _stats, methods=["GET"])
admin_router.add_api_route("/samples", _samples, methods=["GET"])
admin_router.add_api_route("/flag", _flag, methods=["POST"])


@admin_router.post("/install/{agent}")
def install_agent_hooks(agent: str) -> dict[str, Any]:
    from ..agent_hooks import install

    try:
        install.install(_agent_or_404(agent))
    except (install.InstallError, OSError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _snapshot(_service())


@admin_router.post("/uninstall/{agent}")
def uninstall_agent_hooks(agent: str) -> dict[str, Any]:
    from ..agent_hooks import install

    try:
        install.uninstall(_agent_or_404(agent))
    except (install.InstallError, OSError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _snapshot(_service())
