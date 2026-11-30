# SPDX-License-Identifier: Apache-2.0
"""Switch for the omlx.ai community site.

omlx.ai (benchmark uploads, optimal-settings lookups, preset bundles) belongs
to the upstream oMLX project. Wardex does not contact it unless the operator
sets ``WARDEX_ENABLE_OMLX_AI=1``.
"""

from __future__ import annotations

import os

ENV_VAR = "WARDEX_ENABLE_OMLX_AI"
DISABLED_DETAIL = (
    "The omlx.ai community site is turned off in Wardex "
    f"(set {ENV_VAR}=1 to turn it on)."
)


def community_site_enabled() -> bool:
    return os.environ.get(ENV_VAR, "").strip().lower() in {"1", "true", "yes", "on"}
