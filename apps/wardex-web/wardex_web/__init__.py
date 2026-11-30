# SPDX-License-Identifier: Apache-2.0
"""Wardex browser admin UI, mounted by wardex.server unless it runs headless."""

from .routes import WebUIHost, require_admin, router, set_host

__all__ = ["WebUIHost", "require_admin", "router", "set_host"]
