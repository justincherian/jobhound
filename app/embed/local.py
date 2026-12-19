"""fastembed (ONNX Runtime, CPU) wrapper. The model downloads on first use into
{data_dir}/models. Never instantiated in tests (they use FakeEmbedder)."""

from __future__ import annotations

from typing import Sequence

import numpy as np

from app.config import Settings
from app.embed.base import normalize_rows


class LocalEmbedder:
    dim = 384

    def __init__(self, settings: Settings) -> None:
        self.model_name = settings.embed_model
        self.cache_dir = settings.data_dir / "models"
        self._model = None

    def _load(self):
        if self._model is None:
            from fastembed import TextEmbedding

            self.cache_dir.mkdir(parents=True, exist_ok=True)
            self._model = TextEmbedding(model_name=self.model_name, cache_dir=str(self.cache_dir), threads=2)
        return self._model

    def embed(self, texts: Sequence[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float32)
        vecs = list(self._load().embed(list(texts), batch_size=16))
        m = normalize_rows(np.stack(vecs))
        self.dim = m.shape[1]
        return m


_SINGLETON: dict[str, LocalEmbedder] = {}


def get_embedder(settings: Settings) -> LocalEmbedder:
    e = _SINGLETON.get(settings.embed_model)
    if e is None:
        e = _SINGLETON[settings.embed_model] = LocalEmbedder(settings)
    return e
