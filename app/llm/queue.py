"""llm_queue draining (SPEC §1): only in the daily window (origin=auto) or on a click (origin=user).

One request at a time. Before draining, check /_gw/health and the policy. A 503 mid-batch stops
the batch and leaves the rest queued for the next window. Never polls, never loops on retries.
Every call is logged to llm_call (prompt hash, model, latency, tokens, parse success).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from pydantic import BaseModel, ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import session_scope
from app.llm import policy
from app.llm.gateway import Gateway, GatewayError, GatewayUnavailable
from app.llm.prompts import prompt_hash
from app.models import LlmCall, LlmQueue


class LlmParseError(Exception):
    pass


class CallBudgetSpent(Exception):
    """The per-window / per-click call cap is reached: stop before sending."""


class ItemFailed(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass
class LlmContext:
    settings: Settings
    sm: sessionmaker[Session]
    gateway: Gateway
    clock: Any
    origin: str = "auto"
    max_calls: int = 60
    progress: Any = None  # optional callback(stage: str) for the live task cards
    calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0


def _ctx_stage(self: "LlmContext", stage: str) -> None:
    if self.progress:
        try:
            self.progress(stage)
        except Exception:  # a UI callback must never break LLM work
            pass


LlmContext.stage = _ctx_stage  # type: ignore[attr-defined]

Processor = Callable[[LlmContext, LlmQueue], Awaitable[dict[str, Any] | None]]
PROCESSORS: dict[str, Processor] = {}


PROCESSOR_MODULES = ("app.llm.score", "app.resume.parse", "app.resume.tailor", "app.letters.generate",
                     "app.resume.suggest")


def load_processors() -> None:
    import importlib

    for mod in PROCESSOR_MODULES:
        try:
            importlib.import_module(mod)
        except ModuleNotFoundError as e:
            if e.name != mod:
                raise


def processor(kind: str):
    def deco(fn: Processor) -> Processor:
        PROCESSORS[kind] = fn
        return fn

    return deco


def _log_call(ctx: LlmContext, *, kind: str, prompt_name: str, phash: str, model: str | None, latency: float,
              tin: int, tout: int, status: int, parse_ok: bool, error_class: str | None) -> None:
    with session_scope(ctx.sm) as s:
        s.add(LlmCall(ts=ctx.clock.now(), kind=kind, origin=ctx.origin, prompt_name=prompt_name, prompt_hash=phash,
                      model=model, latency_s=latency, tokens_in=tin, tokens_out=tout, status_code=status,
                      parse_ok=parse_ok, error_class=error_class))


def _extract_json(text: str) -> Any:
    t = text.strip()
    if t.startswith("```"):
        t = t.strip("`")
        t = t[t.find("\n") + 1:] if "\n" in t else t
    start = min([i for i in (t.find("{"), t.find("[")) if i >= 0], default=-1)
    if start > 0:
        t = t[start:]
    return json.loads(t)


async def call_json(ctx: LlmContext, *, kind: str, prompt_name: str, messages: list[dict[str, Any]],
                    schema: dict[str, Any], model_cls: type[BaseModel], temperature: float = 0.2,
                    max_tokens: int | None = None, parse_retry: bool = True) -> BaseModel:
    """Schema-constrained call, validated with Pydantic; retry once on a parse failure."""
    phash = prompt_hash(*(json.dumps(m, sort_keys=True) for m in messages))
    last_err = "ParseError"
    for attempt in range(2 if parse_retry else 1):
        if ctx.calls >= ctx.max_calls:
            raise CallBudgetSpent()
        res = await ctx.gateway.chat(messages, schema_name=prompt_name, schema=schema, temperature=temperature,
                                     max_tokens=max_tokens, origin=ctx.origin)
        ctx.calls += 1
        ctx.tokens_in += res.tokens_in
        ctx.tokens_out += res.tokens_out
        try:
            obj = model_cls.model_validate(_extract_json(res.content))
        except (ValueError, ValidationError) as e:
            last_err = type(e).__name__
            _log_call(ctx, kind=kind, prompt_name=prompt_name, phash=phash, model=res.model, latency=res.latency_s,
                      tin=res.tokens_in, tout=res.tokens_out, status=res.status, parse_ok=False, error_class=last_err)
            continue
        _log_call(ctx, kind=kind, prompt_name=prompt_name, phash=phash, model=res.model, latency=res.latency_s,
                  tin=res.tokens_in, tout=res.tokens_out, status=res.status, parse_ok=True, error_class=None)
        return obj
    raise LlmParseError(last_err)


async def call_text(ctx: LlmContext, *, kind: str, prompt_name: str, messages: list[dict[str, Any]],
                    temperature: float = 0.4, max_tokens: int | None = None) -> str:
    phash = prompt_hash(*(json.dumps(m, sort_keys=True) for m in messages))
    if ctx.calls >= ctx.max_calls:
        raise CallBudgetSpent()
    res = await ctx.gateway.chat(messages, temperature=temperature, max_tokens=max_tokens, origin=ctx.origin)
    ctx.calls += 1
    ctx.tokens_in += res.tokens_in
    ctx.tokens_out += res.tokens_out
    ok = bool(res.content.strip())
    _log_call(ctx, kind=kind, prompt_name=prompt_name, phash=phash, model=res.model, latency=res.latency_s,
              tin=res.tokens_in, tout=res.tokens_out, status=res.status, parse_ok=ok,
              error_class=None if ok else "EmptyContent")
    return res.content


@dataclass
class DrainResult:
    status: str  # ok|quiet_hours|gaming|gateway_unreachable|wake_budget_spent|stopped_503|nothing_queued
    message: str = ""
    processed: int = 0
    failed: int = 0
    remaining: int = 0
    calls: int = 0
    woke: bool = False
    item_status: dict[int, str] = field(default_factory=dict)
    results: dict[int, Any] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        return {"status": self.status, "message": self.message, "processed": self.processed, "failed": self.failed,
                "remaining": self.remaining, "llm_calls": self.calls, "woke": self.woke}


def queued_count(sm: sessionmaker[Session]) -> int:
    with session_scope(sm) as s:
        return int(s.scalar(select(func.count(LlmQueue.id)).where(LlmQueue.status == "queued")) or 0)


async def drain(settings: Settings, sm: sessionmaker[Session], gateway: Gateway, clock, *, origin: str,
                item_ids: list[int] | None = None, max_calls: int | None = None, progress=None) -> DrainResult:
    """origin='auto': the daily window, all queued items, at most LLM_MAX_CALLS_PER_WINDOW calls.
    origin='user': a click; item_ids are the items the user asked for."""
    load_processors()
    now = clock.now()
    cap = settings.llm_max_calls_per_window if origin == "auto" else settings.llm_max_calls_per_click
    max_calls = cap if max_calls is None else min(max_calls, cap)
    # local quiet hours: automatic work sends nothing at all (not even the health check)
    if policy.local_quiet_now(settings, now) and policy.quiet_blocks(settings, origin):
        return DrainResult("quiet_hours", policy.MESSAGES["quiet_hours"], remaining=queued_count(sm))
    with session_scope(sm) as s:
        q = select(LlmQueue.id).where(LlmQueue.status == "queued").order_by(LlmQueue.id)
        if item_ids is not None:
            q = q.where(LlmQueue.id.in_(item_ids))
        ids = list(s.scalars(q))
    if not ids:
        return DrainResult("nothing_queued", remaining=queued_count(sm))
    if progress:
        progress("checking_gpu")
    health = await gateway.health()
    dec = policy.decide(settings, sm, health, origin=origin, now_utc=now)
    if not dec.allowed:
        return DrainResult(dec.reason, dec.message, remaining=queued_count(sm))
    if dec.will_wake:
        policy.record_wake(sm, origin, now)
    if progress:
        progress("waking_gpu" if dec.will_wake else "running")
    ctx = LlmContext(settings, sm, gateway, clock, origin=origin, max_calls=max_calls, progress=progress)
    out = DrainResult("ok", dec.message, woke=dec.will_wake)
    for item_id in ids:
        if ctx.calls >= max_calls:
            break
        if policy.local_quiet_now(settings, clock.now()) and policy.quiet_blocks(settings, origin):
            # an automatic batch never runs into quiet hours
            out.status, out.message = "quiet_hours", policy.MESSAGES["quiet_hours"]
            break
        with session_scope(sm) as s:
            item = s.get(LlmQueue, item_id)
            if item is None or item.status != "queued":
                continue
            item.status = "running"
            item.attempts = (item.attempts or 0) + 1
            item.updated_at = clock.now()
            s.flush()
            s.expunge(item)
        fn = PROCESSORS.get(item.kind)
        new_status, err, result = "done", None, None
        try:
            if fn is None:
                raise ItemFailed("no_processor")
            result = await fn(ctx, item)
        except GatewayUnavailable as e:
            _set(sm, item_id, "queued", f"unavailable:{e.reason}", None, clock)
            if e.reason == "quiet_hours":
                out.status, out.message = "quiet_hours", policy.MESSAGES["quiet_hours"]
            else:
                out.status, out.message = "stopped_503", policy.MESSAGES["gaming"]
            out.item_status[item_id] = "queued"
            break
        except CallBudgetSpent:
            _set(sm, item_id, "queued", None, None, clock)
            out.item_status[item_id] = "queued"
            break
        except LlmParseError as e:
            new_status, err = "failed", f"parse:{e}"
        except GatewayError as e:
            new_status, err = "failed", f"http:{e.status}"
            if e.status in (401, 403):  # bad key: stop, don't burn the batch
                _set(sm, item_id, "queued", err, None, clock)
                out.status, out.message = "auth_error", "LLM key rejected"
                out.item_status[item_id] = "queued"
                break
        except ItemFailed as e:
            new_status, err = "failed", e.reason
        except Exception as e:  # never leave an item stuck in "running"
            new_status, err = "failed", f"error:{type(e).__name__}"
        _set(sm, item_id, new_status, err, result, clock)
        out.item_status[item_id] = new_status
        out.results[item_id] = result
        if new_status == "done":
            out.processed += 1
        else:
            out.failed += 1
    out.calls = ctx.calls
    out.remaining = queued_count(sm)
    return out


def _set(sm, item_id: int, status: str, err: str | None, result: Any, clock) -> None:
    with session_scope(sm) as s:
        it = s.get(LlmQueue, item_id)
        it.status = status
        it.last_error = err
        if result is not None:
            it.result = result
        it.updated_at = clock.now()
