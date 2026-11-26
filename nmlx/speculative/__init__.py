# SPDX-License-Identifier: Apache-2.0
"""nmlx speculative-decoding wrappers.

This package collects integration code that bridges nmlx scheduling/cache
infrastructure with upstream speculative-decoding implementations in mlx-lm
and mlx-vlm. Pure helpers (no business logic of their own) so the surface
of internal-API dependencies is easy to audit on each upstream bump.
"""
