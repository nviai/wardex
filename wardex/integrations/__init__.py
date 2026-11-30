"""Integration registry for external coding tools."""

from wardex.integrations.base import Integration, IntegrationContext
from wardex.integrations.claude import ClaudeCodeIntegration
from wardex.integrations.claude_desktop_app import ClaudeDesktopAppIntegration
from wardex.integrations.codex import CodexIntegration
from wardex.integrations.codex_app import CodexAppIntegration
from wardex.integrations.copilot import CopilotIntegration
from wardex.integrations.dsh import DshIntegration
from wardex.integrations.hermes import HermesIntegration
from wardex.integrations.openclaw import OpenClawIntegration
from wardex.integrations.opencode import OpenCodeIntegration
from wardex.integrations.pi import PiIntegration
from wardex.integrations.vibe import VibeIntegration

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
