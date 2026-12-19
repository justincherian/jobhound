"""Anti-fabrication guardrail (SPEC §0 rule 3, §7, §8), enforced in code.

A proposed text (tailored bullet, summary, cover-letter paragraph) is checked against the
master resume. Blocking issues:
- number:      a number/metric not present in the cited source bullet (or, without a cited
               bullet, not anywhere in the master)
- new_term:    a proper noun, acronym or tool-like token (C++, ROS2, Node.js) that appears
               nowhere in the master: new employers, titles, tools, degrees, certifications
- known_skill: a common tool/skill word not in the master (lowercase too: "python", "kubernetes")
- from_posting: a content word taken from the job posting that the master doesn't contain
               (keyword stuffing is fabrication too)
The UI shows these in red and Accept is refused server-side while any remain.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

_NUM = re.compile(r"(?<![\w.])\$?\d+(?:[.,]\d+)*(?:\s?(?:%|percent|x|k|m|mm|b|\+))?(?![\w])", re.I)
_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9+#.\-/]*[A-Za-z0-9+#]|[A-Za-z]")
_WORD = re.compile(r"[a-z][a-z0-9+#\-]{2,}")

STOPWORDS = set("""
a an and are as at be been being but by can could did do does for from had has have he her his how i if in into
is it its may me more most my no not of on or our out over own per she so some such than that the their them then
there these they this those through to too under up us very was we were what when where which while who why will
with within without would you your yours also across after again all am any because before between both each few
further here just less many much must new now off once only other same should since still upon via whose able
role team teams work worked working using use used build built led lead leading own owned owning drove drive
help helped across company companies experience experienced years year month months day days strong ability skills
skill join looking seeking ideal candidate candidates responsibilities requirements qualifications preferred
required plus etc including include includes based level senior junior staff principal engineer engineers
engineering manager management position job opportunity opportunities apply benefits salary range equal
""".split())

COMMON_WORDS_CAPITALIZED = set("""
i a an the in on at for to of and or but with by from as is was we our my this that these those it its
built led designed developed created owned managed delivered improved reduced increased drove launched shipped
implemented wrote authored mentored partnered collaborated established ran scaled automated optimized
architected defined integrated validated tested deployed maintained supported trained coordinated
dear hiring team sincerely regards thank thanks best hello
january february march april may june july august september october november december
mon tue wed thu fri sat sun monday tuesday wednesday thursday friday saturday sunday
""".split())

KNOWN_SKILLS = set("""
python java javascript typescript golang rust c++ c# matlab simulink labview ros ros2 linux docker kubernetes aws gcp
azure terraform ansible pytorch tensorflow jax keras opencv pcl numpy pandas scipy cuda tensorrt onnx sql postgres
postgresql mysql mongodb redis kafka spark hadoop airflow react node.js django flask fastapi graphql git jenkins
gitlab github canoe canalyzer autosar dspace vector can lin flexray ethernet lidar radar slam kalman yolo
solidworks catia nx creo ansys abaqus altium kicad fpga verilog vhdl embedded rtos qnx carsim adams gazebo
isaac unity unreal blender figma tableau excel jira confluence six-sigma pmp
""".split())


def numbers_in(text: str) -> set[str]:
    out = set()
    for m in _NUM.finditer(text or ""):
        n = m.group(0).lower().replace(" ", "").replace(",", "").replace("$", "")
        n = n.replace("percent", "%")
        out.add(n)
    return out


def _norm_num_set(texts: Iterable[str]) -> set[str]:
    s: set[str] = set()
    for t in texts:
        for n in numbers_in(t):
            s.add(n)
            s.add(re.sub(r"[^0-9.]", "", n))  # "40%" also allows "40"
    return s


def master_text(master: dict[str, Any]) -> str:
    parts: list[str] = []

    def walk(v: Any) -> None:
        if isinstance(v, str):
            parts.append(v)
        elif isinstance(v, dict):
            for k, x in v.items():
                if k != "id":
                    walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)

    walk(master)
    return "\n".join(parts)


def _vocab(text: str) -> set[str]:
    low = text.lower()
    toks = set(re.findall(r"[a-z0-9][a-z0-9+#.\-/]*", low))
    # also split compound tokens (sensor-fusion, a/b) so parts count as known
    for t in list(toks):
        for part in re.split(r"[-/.]", t):
            if part:
                toks.add(part)
    toks |= {t.rstrip(".") for t in toks}
    return toks


def _stem(w: str) -> str:
    for suf in ("ing", "ed", "es", "s"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            return w[: -len(suf)]
    return w


@dataclass
class Issue:
    kind: str  # number|new_term|known_skill|from_posting|missing_source
    token: str


@dataclass
class GuardResult:
    issues: list[Issue] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        return bool(self.issues)

    def as_list(self) -> list[dict[str, str]]:
        return [{"kind": i.kind, "token": i.token} for i in self.issues]


class Guardrail:
    def __init__(self, master: dict[str, Any], posting_text: str = "") -> None:
        self.master = master
        self.text = master_text(master)
        self.vocab = _vocab(self.text)
        self.vocab_stems = {_stem(w) for w in self.vocab}
        self.master_numbers = _norm_num_set([self.text])
        self.posting_vocab = _vocab(posting_text) if posting_text else set()
        from app.resume.schema import bullet_index

        self.bullets = bullet_index(master)

    def _known(self, tok: str) -> bool:
        t = tok.lower().rstrip(".")
        if t in self.vocab or _stem(t) in self.vocab_stems:
            return True
        parts = [p for p in re.split(r"[-/]", t) if p]
        return len(parts) > 1 and all(p in self.vocab or _stem(p) in self.vocab_stems for p in parts)

    def check(self, text: str, *, source_ids: list[str] | None = None, require_source: bool = False) -> GuardResult:
        r = GuardResult()
        seen: set[tuple[str, str]] = set()

        def add(kind: str, tok: str) -> None:
            if (kind, tok.lower()) not in seen:
                seen.add((kind, tok.lower()))
                r.issues.append(Issue(kind, tok))

        if require_source:
            if not source_ids:
                add("missing_source", "source_bullet_id")
            for sid in source_ids or []:
                if sid not in self.bullets:
                    add("missing_source", sid)
        # numbers: must come from the cited bullet(s); without a citation, from the master
        allowed_nums = (_norm_num_set(self.bullets[s] for s in source_ids or [] if s in self.bullets)
                        if source_ids else self.master_numbers)
        for n in numbers_in(text):
            bare = re.sub(r"[^0-9.]", "", n)
            if n not in allowed_nums and bare not in allowed_nums:
                add("number", n)
        # proper nouns / acronyms / tool-like tokens not in the master
        sentences = re.split(r"(?<=[.!?:;])\s+|\n+|^\s*[•\-*]\s*", text)
        for sent in sentences:
            toks = _TOKEN.findall(sent)
            for i, tok in enumerate(toks):
                if self._known(tok):
                    continue
                low = tok.lower()
                looks_tool = bool(re.search(r"[0-9+#]|\.[a-z]", tok)) and not tok.replace(".", "").isdigit()
                is_acronym = tok.isupper() and len(tok) >= 2
                is_proper = tok[0].isupper() and i > 0 and low not in COMMON_WORDS_CAPITALIZED
                if low in KNOWN_SKILLS:
                    add("known_skill", tok)
                elif looks_tool or is_acronym or is_proper:
                    add("new_term", tok)
        # words lifted from the posting that the master doesn't have
        if self.posting_vocab:
            for w in set(_WORD.findall(text.lower())):
                if w in STOPWORDS or len(w) < 4 or self._known(w):
                    continue
                if w in self.posting_vocab:
                    add("from_posting", w)
        return r
