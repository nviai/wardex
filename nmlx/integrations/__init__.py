"""Integration registry for external coding tools."""

from nmlx.integrations.base import Integration, IntegrationContext
from nmlx.integrations.claude import ClaudeCodeIntegration
from nmlx.integrations.claude_desktop_app import ClaudeDesktopAppIntegration
from nmlx.integrations.codex import CodexIntegration
from nmlx.integrations.codex_app import CodexAppIntegration
from nmlx.integrations.copilot import CopilotIntegration
from nmlx.integrations.dsh import DshIntegration
from nmlx.integrations.hermes import HermesIntegration
from nmlx.integrations.openclaw import OpenClawIntegration
from nmlx.integrations.opencode import OpenCodeIntegration
from nmlx.integrations.pi import PiIntegration
from nmlx.integrations.vibe import VibeIntegration

INTEGRATIONS: dict[str, Integration] = {
    "claude": ClaudeCodeIntegration(),
    "claude_desktop": ClaudeDesktopAppIntegration(),
    "codex": CodexIntegration(),
    "codex_app": CodexAppIntegration(),
    "opencode": OpenCodeIntegration(),
    "openclaw": OpenClawIntegration(),
    "hermes": HermesIntegration(),
    "pi": PiIntegration(),
    "vibe": VibeIntegration(),
    "copilot": CopilotIntegration(),
    "dsh": DshIntegration(),
}


def get_integration(name: str) -> Integration | None:
    """Get an integration by name."""
    return INTEGRATIONS.get(name)


def list_integrations() -> list[Integration]:
    """List all available integrations."""
    return list(INTEGRATIONS.values())


__all__ = [
    "Integration",
    "IntegrationContext",
    "ClaudeCodeIntegration",
    "ClaudeDesktopAppIntegration",
    "CodexAppIntegration",
    "CopilotIntegration",
    "DshIntegration",
    "HermesIntegration",
    "INTEGRATIONS",
    "get_integration",
    "list_integrations",
]
