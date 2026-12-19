"""Per-person search profiles (Justin, 2026-12-20): suggest titles/skills/seniority/location from a
person's OWN resume (LLM, or a no-LLM fallback from their job titles), the user edits, and it becomes
that person's profile, linked to their resume."""

from __future__ import annotations

import json
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.db import get_setting, session_scope, set_setting
from app.llm import prompts
from app.llm.queue import ItemFailed, LlmContext, call_json, processor
from app.llm.schemas import PROFILE_SUGGESTION_SCHEMA, SENIORITY_LEVELS, ProfileSuggestion
from app.models import Resume, SearchProfile
from app.pipeline.normalize import BAY_AREA_CITIES, infer_seniority, parse_location

_LEVEL_WORDS = re.compile(r"\b(senior|sr\.?|staff|principal|lead|junior|jr\.?|associate|chief|head of|ii|iii|iv|i)\b",
                          re.I)
KEY = "profile_suggestion:{rid}"


def fallback_suggestion(master: dict[str, Any]) -> dict[str, Any]:
    """No LLM: the person's own titles without level words, levels from the latest title."""
    work = master.get("work") or []
    titles: list[str] = []
    for w in work:
        t = (w.get("title") or "").strip()
        base = " ".join(_LEVEL_WORDS.sub(" ", t).replace(",", " ").split())
        for x in (base, t):
            if x and x.lower() not in {y.lower() for y in titles}:
                titles.append(x)
    latest = infer_seniority(work[0].get("title")) if work else None
    order = list(SENIORITY_LEVELS)
    if latest in order:
        i = order.index(latest)
        seniority = order[max(0, i - 1): i + 2]
    else:
        seniority = ["mid", "senior"]
    return {"titles": titles[:12], "must_have": [], "exclude": ["intern"], "seniority": seniority,
            "location": (master.get("basics") or {}).get("location", ""), "remote_ok": True, "source": "resume_titles"}


def get_suggestion(sm: sessionmaker[Session], rid: int) -> dict[str, Any] | None:
    with session_scope(sm) as s:
        return get_setting(s, KEY.format(rid=rid))


def locations_for(location: str) -> list[str]:
    loc = parse_location(location)
    if loc.bay_area or (loc.city in BAY_AREA_CITIES):
        return ["Bay Area"]
    return [location] if location.strip() else []


@processor("suggest_profile")
async def suggest_item(ctx: LlmContext, item) -> dict[str, Any]:
    rid = item.payload["resume_id"]
    with session_scope(ctx.sm) as s:
        r = s.get(Resume, rid)
        if r is None or not r.master:
            raise ItemFailed("no_master")
        master = r.master
    messages = [{"role": "system", "content": prompts.body("suggest_profile")},
                {"role": "user", "content": prompts.tag("resume", json.dumps(master, ensure_ascii=False, sort_keys=True))}]
    out: ProfileSuggestion = await call_json(ctx, kind="suggest_profile", prompt_name="suggest_profile",
                                             messages=messages, schema=PROFILE_SUGGESTION_SCHEMA,
                                             model_cls=ProfileSuggestion, temperature=0.3)
    sug = out.model_dump()
    if not sug["titles"]:
        sug = fallback_suggestion(master)
    else:
        sug["source"] = "llm"
    with session_scope(ctx.sm) as s:
        set_setting(s, KEY.format(rid=rid), sug)
    return {"titles": len(sug["titles"])}


# ------------------------------------------------------------------ people (a person = a resume)
def default_resume_id(s: Session) -> int | None:
    r = s.scalars(select(Resume).where(Resume.is_default.is_(True))).first()
    return r.id if r else None


def people(s: Session) -> list[Resume]:
    return list(s.scalars(select(Resume).where(Resume.master.is_not(None)).order_by(Resume.is_default.desc(),
                                                                                    Resume.id)))


def person_profile_ids(s: Session, rid: int) -> set[int]:
    """Profiles that belong to this person: linked to their resume, or unlinked if they're the default."""
    dflt = default_resume_id(s)
    out = set()
    for p in s.scalars(select(SearchProfile)):
        if p.resume_id == rid or (p.resume_id is None and rid == dflt):
            out.add(p.id)
    return out


def person_profiles(s: Session, rid: int, *, include_temporary: bool = False) -> list[SearchProfile]:
    ids = person_profile_ids(s, rid)
    return [p for p in s.scalars(select(SearchProfile).order_by(SearchProfile.id))
            if p.id in ids and (include_temporary or not p.temporary)]
