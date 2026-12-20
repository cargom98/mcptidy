"""Optional embedder interface for hybrid search.

The core install does not pull ML packages. ``mcptidy[embeddings]`` currently
ships the protocol plus a deterministic hashing embedder used when no external
model is configured. Callers can inject any object with ``async embed(texts)``.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Sequence

from mcptidy.search import split_identifier


class HashingEmbedder:
    """Cheap local embedder: hashed bag-of-tokens into a fixed vector.

    This is not a semantic model. It exists so hybrid RRF can be exercised
    without downloading weights, and so ``--mode hybrid`` still runs when
    numpy/sentence-transformers are absent.
    """

    def __init__(self, dim: int = 64) -> None:
        self.dim = dim

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._embed_one(text) for text in texts]

    def _embed_one(self, text: str) -> list[float]:
        vec = [0.0] * self.dim
        tokens = split_identifier(text) or [text.lower()]
        for token in tokens:
            digest = hashlib.sha256(token.encode("utf-8")).digest()
            idx = int.from_bytes(digest[:2], "little") % self.dim
            sign = 1.0 if digest[2] % 2 == 0 else -1.0
            vec[idx] += sign
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]


def default_embedder() -> HashingEmbedder:
    return HashingEmbedder()
