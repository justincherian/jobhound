"""Normalize raw postings (SPEC §6): HTML -> text, location + remote type,
salary ranges, seniority from the title, and the text normalizers dedupe uses."""

from __future__ import annotations

import html as _html
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from selectolax.lexbor import LexborHTMLParser as HTMLParser

# ------------------------------------------------------------------ text
_WS = re.compile(r"[ \t\r\f\v]+")
_BLANKS = re.compile(r"\n\s*\n+")


def html_to_text(s: str | None) -> str:
    """Strip HTML to readable text. Handles entity-escaped HTML (Greenhouse `content`)."""
    if not s:
        return ""
    if "&lt;" in s and "<" not in s:
        s = _html.unescape(s)
    if "<" not in s:
        return _BLANKS.sub("\n\n", _WS.sub(" ", _html.unescape(s))).strip()
    tree = HTMLParser(s)
    for tag in tree.css("script, style, noscript, template"):
        tag.decompose()
    for br in tree.css("br"):
        br.replace_with("\n")
    for blk in tree.css("p, div, li, h1, h2, h3, h4, h5, h6, tr, ul, ol, section"):
        blk.insert_after("\n")
    for li in tree.css("li"):
        li.insert_before("• ")
    root = tree.body or tree.root
    text = root.text(separator="", strip=False) if root else ""
    lines = [_WS.sub(" ", ln).strip() for ln in text.split("\n")]
    out = "\n".join(lines)
    return _BLANKS.sub("\n\n", out).strip()


def ascii_fold(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()


_PUNCT = re.compile(r"[^\w\s]+")


def basic_norm(s: str | None) -> str:
    """lowercase, strip punctuation, collapse whitespace."""
    if not s:
        return ""
    s = ascii_fold(s).lower().replace("&", " and ")
    s = _PUNCT.sub(" ", s)
    return " ".join(s.split())


_COMPANY_SUFFIXES = {"inc", "incorporated", "llc", "l l c", "corp", "corporation", "co", "company", "ltd",
                     "limited", "plc", "gmbh", "ag", "sa", "pbc", "lp", "llp"}


def norm_company(name: str | None) -> str:
    toks = basic_norm(name).split()
    while toks and toks[-1] in _COMPANY_SUFFIXES:
        toks.pop()
    return " ".join(toks)


_TITLE_ABBR = {
    "sr": "senior", "snr": "senior", "jr": "junior", "eng": "engineer", "engr": "engineer",
    "mgr": "manager", "mgmt": "management", "dir": "director", "assoc": "associate",
    "prin": "principal", "swe": "software engineer", "ml": "machine learning", "cv": "computer vision",
    "ii": "2", "iii": "3", "iv": "4",
}


def norm_title(title: str | None) -> str:
    toks = basic_norm(title).split()
    return " ".join(_TITLE_ABBR.get(t, t) for t in toks)


# ------------------------------------------------------------------ location
US_STATES = {
    "alabama": "al", "alaska": "ak", "arizona": "az", "arkansas": "ar", "california": "ca", "colorado": "co",
    "connecticut": "ct", "delaware": "de", "florida": "fl", "georgia": "ga", "hawaii": "hi", "idaho": "id",
    "illinois": "il", "indiana": "in", "iowa": "ia", "kansas": "ks", "kentucky": "ky", "louisiana": "la",
    "maine": "me", "maryland": "md", "massachusetts": "ma", "michigan": "mi", "minnesota": "mn",
    "mississippi": "ms", "missouri": "mo", "montana": "mt", "nebraska": "ne", "nevada": "nv",
    "new hampshire": "nh", "new jersey": "nj", "new mexico": "nm", "new york": "ny", "north carolina": "nc",
    "north dakota": "nd", "ohio": "oh", "oklahoma": "ok", "oregon": "or", "pennsylvania": "pa",
    "rhode island": "ri", "south carolina": "sc", "south dakota": "sd", "tennessee": "tn", "texas": "tx",
    "utah": "ut", "vermont": "vt", "virginia": "va", "washington": "wa", "west virginia": "wv",
    "wisconsin": "wi", "wyoming": "wy", "district of columbia": "dc",
}
_STATE_CODES = set(US_STATES.values())
_US_TOKENS = {"us", "usa", "united states", "united states of america", "u s", "u s a"}

BAY_AREA_CITIES = {
    "oakland", "san francisco", "sf", "berkeley", "emeryville", "alameda", "richmond", "el cerrito", "albany",
    "san leandro", "hayward", "fremont", "newark", "union city", "pleasanton", "livermore", "dublin",
    "san ramon", "walnut creek", "concord", "danville", "orinda", "lafayette", "south san francisco",
    "san bruno", "millbrae", "burlingame", "san mateo", "foster city", "belmont", "san carlos",
    "redwood city", "redwood shores", "menlo park", "palo alto", "east palo alto", "stanford", "los altos",
    "mountain view", "sunnyvale", "santa clara", "san jose", "cupertino", "campbell", "los gatos",
    "milpitas", "saratoga", "brisbane", "daly city", "half moon bay", "morgan hill", "moffett field",
}
_BAY_REGION_WORDS = ("bay area", "silicon valley", "peninsula", "south bay", "east bay", "sf bay")
NON_US_COUNTRIES = {
    "canada": "ca-country", "mexico": "mx", "uk": "gb", "united kingdom": "gb", "england": "gb", "germany": "de",
    "france": "fr", "india": "in", "china": "cn", "japan": "jp", "ireland": "ie", "netherlands": "nl",
    "poland": "pl", "israel": "il", "singapore": "sg", "australia": "au", "brazil": "br", "spain": "es",
    "italy": "it", "sweden": "se", "switzerland": "ch", "korea": "kr", "south korea": "kr", "taiwan": "tw",
    "emea": "emea", "europe": "eu", "apac": "apac", "latam": "latam", "portugal": "pt", "romania": "ro",
    "ukraine": "ua", "argentina": "ar-country", "colombia": "co-country", "philippines": "ph", "vietnam": "vn",
}
_NON_US_RE = re.compile(r"\b(" + "|".join(sorted(map(re.escape, NON_US_COUNTRIES), key=len, reverse=True)) + r")\b")


@dataclass
class Location:
    raw: str
    city: str | None = None
    state: str | None = None
    country: str | None = None
    remote: bool = False
    hybrid: bool = False
    bay_area: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {"city": self.city, "state": self.state, "country": self.country, "remote": self.remote,
                "hybrid": self.hybrid, "bay_area": self.bay_area}

    @property
    def unknown(self) -> bool:
        return not (self.city or self.state or self.country or self.remote or self.bay_area)

    def key(self) -> str:
        """Normalized location string for the fingerprint."""
        if self.city:
            return " ".join(x for x in (self.city, self.state) if x)
        if self.remote:
            return "remote" + (f" {self.country}" if self.country and self.country != "us" else "")
        return basic_norm(self.raw)


def parse_location(raw: str | None) -> Location:
    raw = (raw or "").strip()
    loc = Location(raw=raw)
    low = basic_norm(raw)
    if not low or re.fullmatch(r"\d+ locations?|multiple locations|various locations", low):
        return loc  # unknown
    if re.search(r"\bremote\b|\bwork from home\b|\bwfh\b|\banywhere\b", low):
        loc.remote = True
    if re.search(r"\bhybrid\b", low):
        loc.hybrid = True
    # first location if several ("San Francisco, CA; New York, NY" / " | " / " or ")
    first = re.split(r";|\||\s+or\s+|/", raw)[0]
    parts = [basic_norm(p) for p in first.split(",")]
    parts = [re.sub(r"\b(remote|hybrid|onsite|on site|in office)\b", "", p).strip() for p in parts]
    parts = [p for p in parts if p]
    # strip "united states" tail
    if parts and parts[-1] in _US_TOKENS:
        loc.country = "us"
        parts = parts[:-1]
    if parts and (parts[-1] in _STATE_CODES or parts[-1] in US_STATES):
        loc.state = US_STATES.get(parts[-1], parts[-1])
        loc.country = loc.country or "us"
        parts = parts[:-1]
    if parts:
        city = parts[0]
        if city in _US_TOKENS:
            loc.country = "us"
        elif city in US_STATES:
            loc.state = US_STATES[city]
            loc.country = "us"
        else:
            loc.city = city
    if loc.city in ("sf", "san francisco bay area"):
        loc.city = "san francisco"
        loc.state = loc.state or "ca"
    if loc.city in BAY_AREA_CITIES and loc.state in (None, "ca"):
        loc.state = "ca"
        loc.country = "us"
        loc.bay_area = True
    if loc.city and any(w in loc.city for w in _BAY_REGION_WORDS):
        loc.city = None
    m = _NON_US_RE.search(low)
    if m and loc.state is None:
        loc.country = NON_US_COUNTRIES[m.group(1)]
        if loc.city and loc.city in NON_US_COUNTRIES:
            loc.city = None
    if any(w in low for w in _BAY_REGION_WORDS):
        loc.bay_area = True
        loc.state = loc.state or "ca"
        loc.country = loc.country or "us"
    if loc.remote and loc.country is None and re.search(r"\b(us|usa|united states|u s)\b", low):
        loc.country = "us"
    return loc


def remote_type(loc: Location, hint: str | None = None) -> str:
    """onsite|hybrid|remote|unknown. A structured ATS hint wins over text."""
    h = basic_norm(hint)
    if h:
        if "hybrid" in h:
            return "hybrid"
        if "remote" in h:
            return "remote"
        if h in ("onsite", "on site", "in office", "office"):
            return "onsite"
    if loc.hybrid:
        return "hybrid"
    if loc.remote:
        return "remote"
    if loc.city:
        return "onsite"
    return "unknown"


# ------------------------------------------------------------------ salary
_RANGE = re.compile(
    rf"(?P<cur>USD|US\$|\$)\s?(?P<a>\d{{1,3}}(?:[,\s]\d{{3}})+|\d+(?:\.\d+)?)\s?(?P<ak>[kK])?\s*(?:-|–|—|to)\s*"
    rf"(?:USD|US\$|\$)?\s?(?P<b>\d{{1,3}}(?:[,\s]\d{{3}})+|\d+(?:\.\d+)?)\s?(?P<bk>[kK])?"
    rf"(?P<per>\s*(?:/|per|an|a)\s*(?:hour|hr|year|yr|annum|annually))?",
    re.I,
)


def _num(s: str, k: str | None) -> float:
    v = float(re.sub(r"[,\s]", "", s))
    return v * 1000 if k else v


def parse_salary(text: str | None) -> tuple[float | None, float | None, str | None]:
    """Find a salary range in text. Hourly ranges are annualized (x2080). Returns (min, max, currency)."""
    if not text:
        return None, None, None
    for m in _RANGE.finditer(text):
        a, b = _num(m["a"], m["ak"]), _num(m["b"], m["bk"] or m["ak"])
        per = (m["per"] or "").lower()
        if "h" in per and ("hour" in per or "hr" in per):
            a, b = a * 2080, b * 2080
        if a > b:
            a, b = b, a
        if 15_000 <= a <= 2_000_000 and b <= 3_000_000:
            return a, b, "USD"
    return None, None, None


# ------------------------------------------------------------------ seniority
_SENIORITY_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("intern", re.compile(r"\b(intern|internship|co op|coop)\b")),
    ("director", re.compile(r"\b(director|head of|vp|vice president)\b")),
    ("principal", re.compile(r"\b(principal|distinguished|fellow)\b")),
    ("staff", re.compile(r"\bstaff\b")),
    ("manager", re.compile(r"\b(manager|management)\b")),
    ("lead", re.compile(r"\b(lead|tech lead|team lead)\b")),
    ("senior", re.compile(r"\b(senior|3|4)\b")),
    ("junior", re.compile(r"\b(junior|entry level|new grad|graduate|associate|1)\b")),
    ("mid", re.compile(r"\b(2|mid|intermediate)\b")),
]


def infer_seniority(title: str | None) -> str | None:
    t = norm_title(title)
    for level, rx in _SENIORITY_RULES:
        if rx.search(t):
            return level
    return None
