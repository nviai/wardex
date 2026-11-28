# SPDX-License-Identifier: Apache-2.0
"""nMLX browser admin UI, mounted by nmlx.server unless it runs headless."""

from .routes import WebUIHost, require_admin, router, set_host

__all__ = ["WebUIHost", "require_admin", "router", "set_host"]
