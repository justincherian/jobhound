"""`jobhound check` line for the embedder: model present (or downloadable) and working."""

from __future__ import annotations

from app.checks import check
from app.config import Settings


@check("embedder")
def _embedder(s: Settings):
    import os

    if os.environ.get("JOBHOUND_CHECK_SKIP_EMBED") == "1":
        return {"ok": True, "skipped": True}
    from app.embed.local import get_embedder

    try:
        e = get_embedder(s)
        v = e.embed(["perception engineer"])
        return {"ok": v.shape == (1, e.dim), "model": e.model_name, "dim": int(v.shape[1])}
    except Exception as ex:
        return {"ok": False, "model": s.embed_model, "error_class": type(ex).__name__}
