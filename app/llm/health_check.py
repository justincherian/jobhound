"""`jobhound check` line for the gateway: /_gw/health (never wakes Ryzenous)."""

from __future__ import annotations

import asyncio

from app.checks import check
from app.config import Settings


@check("gateway")
def _gateway(s: Settings):
    from app.llm.gateway import Gateway

    async def run():
        gw = Gateway(s)
        try:
            return await gw.health()
        finally:
            await gw.aclose()

    h = asyncio.run(run())
    out = h.summary()
    out["ok"] = h.reachable
    out["llm_api_key_set"] = bool(s.llm_api_key.get_secret_value())
    return out
