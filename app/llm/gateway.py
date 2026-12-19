"""Client for the wake gateway (CT 104), the only LLM path (SPEC §1).

- GET {root}/_gw/health never wakes Ryzenous.
- GET {base}/models is served from cache while the model is down (no wake).
- POST {base}/chat/completions: Bearer key, reasoning_effort low, json_schema output.
  One request at a time. 503 = unavailable (gaming / quiet hours / down): never retried here.
- JobHound's own calls NEVER carry tools (§0 rule 4): enforced in _assert_no_tools.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.config import Settings


class GatewayUnavailable(Exception):
    """503 or unreachable: defer, don't retry in a loop."""

    def __init__(self, reason: str, status: int = 0) -> None:
        self.reason = reason
        self.status = status
        super().__init__(f"llm unavailable: {reason} ({status})")


class GatewayError(Exception):
    def __init__(self, status: int, error_class: str) -> None:
        self.status = status
        self.error_class = error_class
        super().__init__(f"llm error {status} {error_class}")


@dataclass
class GatewayHealth:
    reachable: bool
    model_up: bool = False
    host_awake: bool = False
    quiet_hours: bool = False
    reported_mode: str = "unknown"  # ai|game|unknown
    raw_keys: list[str] = field(default_factory=list)

    @property
    def gaming(self) -> bool:
        return self.reported_mode == "game"

    def summary(self) -> dict[str, Any]:
        return {"reachable": self.reachable, "model_up": self.model_up, "host_awake": self.host_awake,
                "quiet_hours": self.quiet_hours, "reported_mode": self.reported_mode}


@dataclass
class ChatResult:
    content: str
    model: str
    tokens_in: int
    tokens_out: int
    latency_s: float
    status: int


FORBIDDEN_KEYS = ("tools", "tool_choice", "functions", "function_call", "parallel_tool_calls")


def _assert_no_tools(payload: dict[str, Any]) -> None:
    for k in FORBIDDEN_KEYS:
        if k in payload:
            raise AssertionError(f"JobHound LLM calls never carry {k!r}")


class Gateway:
    """One instance per process; its lock keeps JobHound to one request at a time (single shared slot)."""

    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None, clock=None) -> None:
        self.settings = settings
        self.base = settings.llm_base_url.rstrip("/")
        self.root = self.base[: -len("/v1")] if self.base.endswith("/v1") else self.base
        self.clock = clock
        self._client = httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(settings.llm_timeout_s, connect=15.0))
        self._model: str | None = None if settings.llm_model == "auto" else settings.llm_model
        self._lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self._client.aclose()

    def _auth(self) -> dict[str, str]:
        key = self.settings.llm_api_key.get_secret_value()
        return {"Authorization": f"Bearer {key}"} if key else {}

    def _mono(self) -> float:
        return self.clock.monotonic() if self.clock else time.monotonic()

    async def health(self) -> GatewayHealth:
        try:
            r = await self._client.get(f"{self.root}/_gw/health", timeout=10.0)
            data = r.json() if r.status_code == 200 else {}
        except (httpx.HTTPError, ValueError):
            return GatewayHealth(reachable=False)
        if r.status_code != 200 or not isinstance(data, dict):
            return GatewayHealth(reachable=False)
        mode = str(data.get("reported_mode") or "unknown").lower()
        return GatewayHealth(
            reachable=True,
            model_up=bool(data.get("model_up")),
            host_awake=bool(data.get("host_awake")),
            quiet_hours=bool(data.get("quiet_hours")),
            reported_mode=mode if mode in ("ai", "game") else "unknown",
            raw_keys=sorted(data.keys()),
        )

    async def model_id(self) -> str:
        if self._model:
            return self._model
        try:
            r = await self._client.get(f"{self.base}/models", headers=self._auth(), timeout=15.0)
            r.raise_for_status()
            data = r.json().get("data") or []
        except (httpx.HTTPError, ValueError) as e:
            raise GatewayUnavailable(f"models:{type(e).__name__}") from None
        if not data:
            raise GatewayUnavailable("models:empty")
        self._model = str(data[0]["id"])
        return self._model

    def _quiet_now(self) -> bool:
        from app.config import in_quiet_hours
        from app.timeutil import to_local, utcnow

        now = self.clock.now() if self.clock else utcnow()
        return in_quiet_hours(to_local(now, self.settings.tz).time())

    async def chat(self, messages: list[dict[str, Any]], *, schema_name: str | None = None,
                   schema: dict[str, Any] | None = None, temperature: float = 0.2,
                   max_tokens: int | None = None, origin: str = "auto") -> ChatResult:
        # Single choke point: no automatic JobHound LLM request ever leaves during quiet hours (00:00-05:30);
        # a click (origin="user") may, if LLM_USER_ACTIONS_IN_QUIET_HOURS (default true).
        if self._quiet_now() and (origin != "user" or not self.settings.llm_user_actions_in_quiet_hours):
            raise GatewayUnavailable("quiet_hours")
        model = await self.model_id()
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens or self.settings.llm_max_tokens,
            "reasoning_effort": "low",
            "stream": False,
        }
        if schema is not None:
            payload["response_format"] = {"type": "json_schema",
                                          "json_schema": {"name": schema_name or "result", "schema": schema, "strict": True}}
        _assert_no_tools(payload)
        async with self._lock:
            t0 = self._mono()
            try:
                r = await self._client.post(f"{self.base}/chat/completions", json=payload, headers=self._auth())
            except httpx.TimeoutException:
                raise GatewayUnavailable("timeout") from None
            except httpx.HTTPError as e:
                raise GatewayUnavailable(type(e).__name__) from None
            latency = self._mono() - t0
        if r.status_code == 503:
            raise GatewayUnavailable("503", 503)
        if r.status_code == 429 or r.status_code >= 500:  # overloaded / crashing: stop, don't hammer
            raise GatewayUnavailable(str(r.status_code), r.status_code)
        if r.status_code >= 400:
            raise GatewayError(r.status_code, "HTTPStatus")
        try:
            data = r.json()
            content = data["choices"][0]["message"].get("content") or ""
            usage = data.get("usage") or {}
        except (ValueError, KeyError, IndexError, TypeError):
            raise GatewayError(r.status_code, "BadResponseShape") from None
        return ChatResult(content=content, model=str(data.get("model") or model),
                          tokens_in=int(usage.get("prompt_tokens") or 0),
                          tokens_out=int(usage.get("completion_tokens") or 0),
                          latency_s=round(latency, 3), status=r.status_code)
