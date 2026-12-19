"""Deterministic test embedder: hashed bag of words (+ bigrams). No downloads, no network.
Texts that share words get similar vectors, which is enough to test ranking."""

from __future__ import annotations

import hashlib
import re
from typing import Sequence

import numpy as np

from app.embed.base import normalize_rows

_TOK = re.compile(r"[a-z0-9]+")


class FakeEmbedder:
    model_name = "fake-hash-384"
    dim = 384

    def __init__(self) -> None:
        self.calls = 0
        self.texts_embedded = 0

    def _vec(self, text: str) -> np.ndarray:
        v = np.zeros(self.dim, dtype=np.float32)
        toks = _TOK.findall(text.lower())
        grams = toks + [f"{a} {b}" for a, b in zip(toks, toks[1:])]
        for g in grams:
            h = int.from_bytes(hashlib.md5(g.encode()).digest()[:4], "little")
            v[h % self.dim] += 1.0 if (h >> 31) & 1 else -1.0
        return v

    def embed(self, texts: Sequence[str]) -> np.ndarray:
        self.calls += 1
        self.texts_embedded += len(texts)
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float32)
        return normalize_rows(np.stack([self._vec(t) for t in texts]))
