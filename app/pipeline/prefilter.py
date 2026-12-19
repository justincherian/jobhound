"""Title/location pre-filter before any detail fetch (SPEC §5), from the active profiles."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from app.pipeline.normalize import norm_title, parse_location


def expand_keyword(kw: str) -> list[str]:
    """'ML engineer (autonomy|robotics)' -> ['ml engineer autonomy', 'ml engineer robotics'];
    'ESC/ABS' -> ['esc', 'abs']. Results are norm_title()-normalized."""
    kw = kw.strip()
    m = re.search(r"\(([^)]*)\)", kw)
    if m:
        out: list[str] = []
        for alt in m.group(1).split("|"):
            out.extend(expand_keyword(kw[: m.start()] + alt + kw[m.end():]))
        return out
    if "/" in kw and " " not in kw:
        return [p for part in kw.split("/") for p in expand_keyword(part)]
    n = norm_title(kw)
    return [n] if n else []


def phrase_in(phrase: str, text_norm: str) -> bool:
    return re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", text_norm) is not None


@dataclass
class LocationRule:
    bay_area: bool = False
    cities: set[str] = field(default_factory=set)
    remote_ok: bool = False
    any_location: bool = False

    def allows(self, location_raw: str | None) -> bool:
        if self.any_location:
            return True
        loc = parse_location(location_raw)
        if loc.unknown:
            return True  # unknown or "N locations": keep (hard filters flag it later)
        if self.remote_ok and loc.remote and loc.country in (None, "us"):
            return True
        if self.bay_area and loc.bay_area:
            return True
        if loc.city and loc.city in self.cities:
            return True
        return False


def location_rule(filters: dict[str, Any]) -> LocationRule:
    rule = LocationRule(remote_ok=bool(filters.get("remote_ok")))
    for l in filters.get("locations") or []:
        low = l.lower()
        if "bay area" in low or low in ("sf bay", "peninsula", "south bay", "east bay"):
            rule.bay_area = True
        elif low in ("remote", "us remote", "remote us"):
            rule.remote_ok = True
        else:
            c = parse_location(l).city
            if c:
                rule.cities.add(c)
    if not filters.get("locations") and not rule.remote_ok:
        rule.any_location = True  # no location filter configured
    return rule


@dataclass
class ProfileFilter:
    titles: list[str]
    loc: LocationRule

    def matches(self, title: str, location: str) -> bool:
        t = norm_title(title)
        return any(phrase_in(k, t) for k in self.titles) and self.loc.allows(location)


def build_prefilter(profiles: Iterable[Any]):
    """profiles: SearchProfile rows (keywords={'titles': [...]}, filters={...})."""
    pfs = []
    for p in profiles:
        kws = [e for kw in (p.keywords or {}).get("titles", []) for e in expand_keyword(kw)]
        if kws:
            pfs.append(ProfileFilter(kws, location_rule(p.filters or {})))

    def prefilter(title: str, location: str) -> bool:
        return any(pf.matches(title, location) for pf in pfs)

    return prefilter
