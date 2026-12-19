"""Anti-fabrication guardrail (SPEC §0 rule 3, §7, §8), enforced in code.

A proposed text (tailored bullet, summary, cover letter) may only use words that are
  (a) in the master resume (or the user's own notes), or
  (b) in a curated list of common English / resume words (COMMON), lowercase,
and numbers that are in the cited source bullet (or, without a citation, in the master), compared
WITH their unit ("4" does not allow "4x", "$4" or "4%"). Number words ("forty percent", "a decade",
"doubled") count as numbers. Anything else is a blocking issue:

- number           a number/metric (digits, number words, multipliers) not in the source
- new_term         a capitalized word, acronym or tool-like token (C++, ROS2, Node.js) not in the
                   master, in ANY position (a sentence-initial word is exempt only if it's COMMON)
- known_skill      a tool/skill word not in the master
- from_posting     a word taken from the job posting that the master doesn't contain
- unverified_word  any other word that's neither in the master nor COMMON (e.g. "databricks")
- missing_source   a rephrase without a valid source_bullet_id

For cover letters (posting_ok=True), posting words and numbers are allowed only in sentences that
don't speak about the candidate (no I/me/my/I've...): "Your posting asks for Bazel" is fine,
"I used Bazel daily" is not.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

# ------------------------------------------------------------------ word lists
COMMON = set("""
a an the and or but nor so yet for of in on at to from by with without within into onto over under above below
across through throughout between among around about against along after before during until since while
as than then that this these those there here where when which who whom whose what why how whether if
is are was were be been being am do does did done doing have has had having will would shall should can could
may might must not no yes also very more most less least much many few several some any each every all both
either neither other others another such same own only just even still again further once
i me my mine myself we us our ours ourselves you your yours yourself he him his she her it its they them their
i'm i've i'd i'll we're we've you're you've it's that's let's don't didn't doesn't isn't wasn't can't won't
new existing key critical core main major minor primary secondary multiple various complex simple technical
large small high low long short fast slow early late first second third last next previous current former
real time end cross full day daily weekly monthly annual year years month months week weeks hour hours
minute minutes team teams group groups people person engineer engineers engineering developer developers
manager managers lead leads leader leaders member members partner partners customer customers client clients
user users stakeholder stakeholders vendor vendors supplier suppliers company companies organization
organizations department business product products program programs project projects platform platforms
system systems process processes pipeline pipelines tool tools tooling framework frameworks service services
solution solutions feature features component components module modules design designs development production
prototype prototypes test tests testing validation verification release releases launch launches deployment
deployments integration integrations infrastructure architecture data dataset datasets model models analysis
analyses report reports reporting documentation docs requirements requirement specification specifications
standard standards quality performance reliability safety security availability scalability efficiency
accuracy precision latency throughput cost costs time cycle cycles speed coverage capacity uptime downtime
defects defect issues issue bugs bug failures failure errors error risk risks plan plans roadmap strategy goals
goal results result impact outcomes outcome value growth scale
work worked working use used using build built building create created creating develop developed developing
designed designing led leading manage managed managing own owned owning drive drove driving
deliver delivered delivering improve improved improving reduce reduced reducing increase increased increasing
cut cutting decrease decreased lower lowered raise raised boost boosted grow grew grown expand expanded
implement implemented implementing write wrote written writing author authored mentor mentored mentoring
coach coached train trained training teach taught partnered partnering collaborate collaborated
collaborating coordinate coordinated coordinating establish established run ran running scaled scaling
automate automated automating optimize optimized optimizing architect architected define defined defining
integrate integrated integrating validate validated validating tested verify verified deploy deployed
maintain maintained maintaining support supported supporting launched ship shipped shipping
analyze analyzed analyzing evaluate evaluated assess assessed review reviewed investigate investigated
debug debugged diagnose diagnosed resolve resolved solve solved fix fixed identify identified discover
discovered research researched propose proposed present presented communicate communicated document documented
specify specified planned prioritize prioritized organize organized streamline streamlined standardize
standardized enable enabled empower empowered spearhead spearheaded pioneer pioneered introduce introduced
transform transformed modernize modernized migrate migrated refactor refactored rebuild rebuilt upgrade upgraded
configure configured install installed operate operated monitor monitored measure measured track tracked
calibrate calibrated tune tuned modeled simulate simulated characterize characterized
ensure ensured provide provided deliverable deliverables serve served help helped assist assisted
oversee oversaw supervise supervised hire hired recruit recruited interview interviewed onboard onboarded
negotiate negotiated influence influenced align aligned unify unified consolidate consolidated
contribute contributed participate participated join joined bring brought take took make made
set get got give gave keep kept show showed see saw find found learn learned know knew think thought
want wanted need needed like look looking hope hoped believe welcome welcomed enjoy enjoyed appreciate
apply applied applying role roles position opportunity opportunities interest interested
experience experienced background skills skill expertise knowledge ability strong solid deep proven
hands practical direct directly closely clearly quickly reliably consistently successfully effectively
efficiently together independently responsible responsibility ownership accountable
internal external global local remote onsite hybrid office field
dear hiring sincerely regards thank thanks best hello kind warm wishes forward hearing
next step steps conversation chance discuss talk call
january february march april may june july august september october november december
monday tuesday wednesday thursday friday saturday sunday today tomorrow
approach approaches method methods technique techniques practice practices way ways part parts piece pieces
side sides area areas level levels stage stages phase phases thing things kind kinds type types
problem problems challenge challenges question questions answer answers idea ideas example examples
reason reasons point points detail details fact facts case cases needs workstream
reliable robust efficient scalable stable accurate precise consistent repeatable maintainable modular
automatic manual custom facing grade ongoing continuous continuously regular regularly frequent frequently
upstream downstream offline online back front backend frontend everyday
asks ask asked posting mention mentions describe describes described exactly especially particularly
directly clearly maps map mapped matches match matched fits relevant similar same right well good better
great close closer short-term long-term point based focused focus focusing related across stack
""".split())

KNOWN_SKILLS = set("""
python java javascript typescript golang rust c++ c# matlab simulink labview ros ros2 linux docker kubernetes aws gcp
azure terraform ansible pytorch tensorflow jax keras opencv pcl numpy pandas scipy cuda tensorrt onnx sql postgres
postgresql mysql mongodb redis kafka spark hadoop airflow react node.js django flask fastapi graphql git jenkins
gitlab github canoe canalyzer autosar dspace vector can lin flexray ethernet lidar radar slam kalman yolo
solidworks catia nx creo ansys abaqus altium kicad fpga verilog vhdl embedded rtos qnx carsim adams gazebo
isaac unity unreal blender figma tableau excel jira confluence six-sigma pmp bazel snowflake databricks
""".split())

NUMBER_WORDS = {
    "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17,
    "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
    "seventy": 70, "eighty": 80, "ninety": 90, "hundred": 100, "hundreds": 100, "thousand": 1000,
    "thousands": 1000, "million": 1_000_000, "millions": 1_000_000, "billion": 1_000_000_000,
}
MULTIPLIER_WORDS = {
    "double": "double", "doubled": "double", "doubling": "double", "doubles": "double", "twice": "double",
    "triple": "triple", "tripled": "triple", "tripling": "triple", "quadruple": "quadruple",
    "quadrupled": "quadruple", "half": "half", "halved": "half", "halving": "half", "decade": "decade",
    "decades": "decade", "dozen": "dozen", "dozens": "dozen", "twofold": "twofold", "threefold": "threefold", "fourfold": "fourfold",
    "fivefold": "fivefold", "tenfold": "tenfold", "hundredfold": "hundredfold",
}

FIRST_PERSON = re.compile(r"(?<![\w'])(i|me|my|mine|myself|i'm|i've|i'd|i'll)(?![\w'])", re.I)
_NUM = re.compile(
    r"(?<![\w.])(?P<cur>\$)?(?P<n>\d+(?:[.,]\d+)*)"
    r"(?:(?P<u1>%|\+|×|-?fold\b|[A-Za-z]{1,5}\b)|\s(?P<u2>%|percent\b|x\b|k\b|m\b|b\b|bn\b|×))?"
)
_WORD = re.compile(r"[^\W\d_][\w+#.'\-/]*")


def _fold(s: str) -> str:
    return unicodedata.normalize("NFKC", s or "").replace("’", "'")


def _stem(w: str) -> str:
    for suf in ("ing", "ied", "ies", "ed", "es", "s", "ly"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            base = w[: -len(suf)]
            return base + ("y" if suf in ("ied", "ies") else "")
    return w


# ------------------------------------------------------------------ numbers
def number_tokens(text: str) -> list[str]:
    """Normalized number tokens: '4', '40%', '$4', '4x', '10ms', '3fold', and 'w:<word>' for
    multiplier words (doubled, a decade, ...)."""
    text = _fold(text)
    out: list[str] = []
    for m in _NUM.finditer(text):
        n = m["n"].replace(",", "")
        unit = (m["u1"] or m["u2"] or "").lower().lstrip("-").replace("percent", "%").replace("×", "x")
        out.append(("$" if m["cur"] else "") + n + unit)
    words = [w.lower() for w in re.findall(r"[^\W\d_]+", text)]
    for i, w in enumerate(words):
        if w in NUMBER_WORDS:
            nxt = words[i + 1] if i + 1 < len(words) else ""
            out.append(str(NUMBER_WORDS[w]) + ("%" if nxt == "percent" else ""))
        elif w in MULTIPLIER_WORDS:
            out.append("w:" + MULTIPLIER_WORDS[w])
    return out


def numbers_in(text: str) -> set[str]:
    return set(number_tokens(text))


def _bare(tok: str) -> str | None:
    m = re.fullmatch(r"\$?(\d+(?:\.\d+)?)[a-z%+]*", tok)
    return m.group(1) if m else None


def number_allowed(tok: str, allowed: set[str]) -> bool:
    if tok in allowed:
        return True
    if tok.startswith("w:"):
        return False
    # a bare number may drop the source's unit ("40" from "40%"), never add one
    if re.fullmatch(r"\d+(?:\.\d+)?", tok):
        return any(_bare(a) == tok for a in allowed)
    return False


# ------------------------------------------------------------------ vocab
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


def vocab(text: str) -> set[str]:
    toks: set[str] = set()
    for t in _WORD.findall(_fold(text).lower()):
        t = t.strip(".'-/")
        if not t:
            continue
        toks.add(t)
        toks.add(_stem(t))
        for part in re.split(r"[-/.]", t):
            if part:
                toks.add(part)
                toks.add(_stem(part))
    return toks


COMMON_STEMS = {_stem(w) for w in COMMON} | COMMON


def load_dictionary(path: str | None = None) -> frozenset[str]:
    """Lowercase entries of the system word list (Debian `wamerican`: /usr/share/dict/words).
    Capitalized entries (proper nouns) are skipped. Override with JOBHOUND_DICT. Empty if missing."""
    import os

    p = path or os.environ.get("JOBHOUND_DICT") or "/usr/share/dict/words"
    return _load_dict_cached(p)


from functools import lru_cache  # noqa: E402


@lru_cache(maxsize=4)
def _load_dict_cached(p: str) -> frozenset[str]:
    try:
        with open(p, encoding="utf-8", errors="ignore") as fh:
            return frozenset(w for w in (ln.strip() for ln in fh) if w and w[0].islower() and "'" not in w)
    except OSError:
        return frozenset()


def is_common(low: str) -> bool:
    if low in COMMON_STEMS or _stem(low) in COMMON_STEMS:
        return True
    parts = [p for p in low.split("-") if p]
    return len(parts) > 1 and all(p in COMMON_STEMS or _stem(p) in COMMON_STEMS for p in parts)


@dataclass
class Issue:
    kind: str
    token: str


@dataclass
class GuardResult:
    issues: list[Issue] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        return bool(self.issues)

    def as_list(self) -> list[dict[str, str]]:
        return [{"kind": i.kind, "token": i.token} for i in self.issues]


def sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?:;,])\s+|\n+|\s[–—-]\s", _fold(text)) if s.strip()]


class Guardrail:
    def __init__(self, master: dict[str, Any], posting_text: str = "", extra_text: str = "") -> None:
        """extra_text: the user's own notes (treated like the master)."""
        from app.resume.schema import bullet_index

        self.master = master
        self.text = master_text(master) + "\n" + (extra_text or "")
        self.vocab = vocab(self.text)
        self.master_numbers = numbers_in(self.text)
        self.posting_vocab = vocab(posting_text)
        self.posting_numbers = numbers_in(posting_text)
        self.bullets = bullet_index(master)

    def _in(self, tok: str, voc: set[str]) -> bool:
        t = tok.lower().strip(".'-/")
        if t in voc or _stem(t) in voc:
            return True
        parts = [p for p in re.split(r"[-/]", t) if p]
        return len(parts) > 1 and all(p in voc or _stem(p) in voc or is_common(p) for p in parts)

    def check(self, text: str, *, source_ids: list[str] | None = None, require_source: bool = False,
              posting_ok: bool = False, dictionary: frozenset[str] | None = None) -> GuardResult:
        """dictionary: extra lowercase words allowed (letters only; tailoring stays on COMMON)."""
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
        if source_ids:
            allowed_nums: set[str] = set().union(*(numbers_in(self.bullets[s]) for s in source_ids
                                                   if s in self.bullets))
        else:
            allowed_nums = set(self.master_numbers)
        for sent in sentences(text):
            about_candidate = bool(FIRST_PERSON.search(sent))
            posting_here = posting_ok and not about_candidate
            nums = allowed_nums | (self.posting_numbers if posting_here else set())
            for n in number_tokens(sent):
                if not number_allowed(n, nums):
                    add("number", n[2:] if n.startswith("w:") else n)
            toks = [t.strip(".'-/") for t in _WORD.findall(sent)]
            toks = [t for t in toks if t]
            for i, tok in enumerate(toks):
                low = tok.lower()
                if low in NUMBER_WORDS or low in MULTIPLIER_WORDS or low == "percent":
                    continue  # handled as numbers
                if self._in(tok, self.vocab):
                    continue
                if posting_here and self._in(tok, self.posting_vocab):
                    continue
                looks_tool = bool(re.search(r"[0-9+#]|\.[a-z]", tok))
                is_acronym = sum(c.isupper() for c in tok) >= 2
                common = is_common(low) or bool(dictionary) and (low in dictionary or _stem(low) in dictionary)
                if low in KNOWN_SKILLS or _stem(low) in KNOWN_SKILLS:
                    add("known_skill", tok)
                elif looks_tool or is_acronym:
                    add("new_term", tok)
                elif tok[0].isupper() and not ((i == 0 or posting_ok) and is_common(low)) \
                        and low != "i" and not low.startswith("i'"):
                    # a proper noun, in any position (letters may capitalize COMMON words: "Dear Hiring Team")
                    add("new_term", tok)
                elif not common:
                    add("from_posting" if self._in(tok, self.posting_vocab) else "unverified_word", tok)
        return r
