# SPDX-License-Identifier: Apache-2.0
"""
MLX Model wrappers for nMLX.

This module provides wrappers around mlx-lm and mlx-embeddings
for integration with nMLX's model execution system.
"""

from nmlx.models.llm import MLXLanguageModel
from nmlx.models.embedding import MLXEmbeddingModel, EmbeddingOutput

__all__ = ["MLXLanguageModel", "MLXEmbeddingModel", "EmbeddingOutput"]
