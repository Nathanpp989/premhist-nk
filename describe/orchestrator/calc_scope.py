"""
calc_scope.py — what a Describe request is ABOUT in the whole plant, and the scope that fits it.

design_calc.md R239–R244 (Jim, 2026-10-23: "PremCalc seems to be unusable … it can't seem to create
a calc for anything" — a calc on specific tags asked for "the average temperature for all pump
bearings" was refused because tag-only grounding could not know that SIM-TI-401.PV is Pump P-501's
Bearing Temp). The drafting engine (`calc_authoring.draft_calc`) uses this module for three things:

- **The plant index** (`build_index`): every template with its attributes, its elements (path,
  parent) and each element's bound tags, read once per request through the same read-only
  `ground` (GETs only; capped at `MAX_INDEX_ELEMENTS` element reads). Best effort: a `ground`
  without `templates()` (or any read failure) gives `None` and every feature below is off.
- **Asset context for specific tags** (`asset_map_lines`, `tag_asset`): the compact map
  "tag = element | attribute" (`SIM-TI-401.PV = Pump P-501 | Bearing Temp`) grouped by template
  attribute, capped at `MAX_ASSET_LINES` lines of at most `MAX_ASSET_ENTRIES` entries each (the
  entries the request's words name are always shown; the rest is "… N more" — the cap is said in
  the text, never silent), so a points-scope draft can find "pump bearing temperature".
- **Scope planning** (`plan_scope`): the scope that fits the request — each element of a
  template, one value across them (a rollup on their common parent), one named element, or
  specific tags — decided from the request's words and the plant, never by the model. The scope
  is still never changed silently: a different scope is a PROPOSAL the person confirms with one
  click (`propose`), and a request that reads both ways ("for all pump bearings": per pump, or one
  value across the pumps) is a QUESTION with two clickable choices (`choose`). Requests the whole
  plant cannot serve (a subject or medium that appears nowhere, a message instead of a calc, a
  shift total on a site without shifts) are refused here, before any model call (`refuse`).
- **Plant-wide sources** (`source_scope`): when a draft in the current scope is refused because a
  need has no listed source, the need is looked up in the WHOLE plant; a source elsewhere becomes
  a scope proposal, never a refusal (R242).

Pure functions over the index except `build_index` (reads). Nothing here saves anything.
"""

from __future__ import annotations

import contextvars
import asyncio
import copy
import inspect
import os
import re
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# ── the caps ──────────────────────────────────────────────────────────
#
# Two different jobs, and conflating them is what kept the index small. `MAX_INDEX_ELEMENTS`
# decides what the engine KNOWS; the others decide what the prompt SHOWS. Only the second kind
# costs tokens, so the first can be raised a long way as soon as reading it is no longer serial
# (see `_read_elements`) and the index is only rebuilt when the plant changes (r17's version key).
#
# Every one is settable without a code change, because the right number depends on the plant.
MAX_INDEX_ELEMENTS = 2000          # element reads for the plant index; env ORCH_PLANT_INDEX_MAX
INDEX_CONCURRENCY = 8              # element reads in flight at once; env ORCH_PLANT_INDEX_READERS
MAX_ASSET_LINES = 40               # points scope: "template | attribute" lines in the asset map
MAX_ASSET_ENTRIES = 6              # tag = element entries shown per line (+ every one the request names)
MAX_EXTRA_POINTS = 24              # points scope: tags added to TAGS found because their asset matches

INDEX_MAX_ENV = "ORCH_PLANT_INDEX_MAX"
INDEX_READERS_ENV = "ORCH_PLANT_INDEX_READERS"
ASSET_LINES_ENV = "ORCH_ASSET_MAP_LINES"


def int_env(name: str, default: int, lo: int = 1, hi: int = 1_000_000) -> int:
    """An integer setting from the environment, clamped. A value that is not a number is the
    default rather than a crash: a typo in a start script must not stop Describe."""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return max(lo, min(hi, int(float(raw))))
    except (TypeError, ValueError):
        return default


def index_max_elements() -> int:
    return int_env(INDEX_MAX_ENV, MAX_INDEX_ELEMENTS, 1, 200_000)


def index_readers() -> int:
    return int_env(INDEX_READERS_ENV, INDEX_CONCURRENCY, 1, 32)


def asset_map_lines_cap() -> int:
    return int_env(ASSET_LINES_ENV, MAX_ASSET_LINES, 1, 400)


# ── words ─────────────────────────────────────────────────────────────

_SYN = {
    "temperature": "temp", "temperatures": "temp", "temps": "temp", "temp": "temp",
    "ran": "run", "running": "run", "runs": "run", "runtime": "run", "run": "run",
    "trips": "trip", "tripped": "trip", "tripping": "trip", "trip": "trip",
    "starts": "start", "started": "start", "starting": "start", "startup": "start", "startups": "start",
    "stops": "stop", "stopped": "stop", "stopping": "stop",
    "setpoints": "setpoint", "sp": "setpoint",
    # "status" must be mapped explicitly: the plain -s rule below would stem it to "statu", and
    # then neither _ACTIVITY nor the ("state", "status") test in _attr_strength could ever match
    # it — a request saying "status" missed an attribute named "Status" or "Pump Run State".
    "status": "status", "statuses": "status",
    "vibrations": "vibration", "vib": "vibration", "vibs": "vibration",
    "levels": "level", "currents": "current", "amps": "current", "amp": "current", "amperage": "current",
    "flows": "flow", "flowrate": "flow", "bearings": "bearing",
}
# Words that mean "the run state" of something with a digital state attribute.
_ACTIVITY = frozenset({"run", "trip", "start", "stop", "state", "status", "online", "offline", "uptime",
                       "downtime"})
_GENERIC = frozenset("""
a an the of for to and or in on at by per each every all any from with into over under than then is are
be was were it its this that these those as if when while which what how much many calc calculate
calculation compute total totals count number value values give me i want need please make create write
show average avg mean sum min max minimum maximum highest lowest high low hour hours hourly day days daily
shift shifts week weeks weekly month months monthly year minute minutes second seconds above below more
less over under today yesterday tonight now last past previous current-day full empty alert alarm flag
warn warning when whenever time long spent changed change changes deviation difference between across
combined together altogether overall whole entire plant site area unit units deg degc degf
output outputs result results data track measure report monitor plot trend find get much well also just
only into out up down rate ratio percent percentage there their they them his her our my your liquid
""".split())
# Media a request may name as the THING measured ("steam flow"): when the plant mentions it nowhere,
# the request is about data this plant does not have (R243).
_MEDIA = frozenset("""steam gas fuel oil water air nitrogen oxygen hydrogen coolant glycol ammonia chlorine
diesel condensate slurry brine acid caustic propane methane""".split())
_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9\-_.']*")
_TIME_NOUNS = frozenset({"hour", "hours", "day", "days", "shift", "shifts", "week", "weeks", "month",
                         "months", "minute", "minutes", "second", "seconds", "year", "years", "morning",
                         "night", "evening", "midnight", "time", "run", "batch"})


# Unicode look-alikes a model (or a paste) puts into a name: the dashes and hyphens U+2010–U+2015,
# U+2212 minus, U+2043, the small / full-width hyphen-minus → "-"; no-break, narrow and other
# spaces → " "; soft hyphen and zero-width characters → nothing. "SIM‑TI‑401.PV" (U+2011) is
# SIM-TI-401.PV (the PremHist manual v1.4 capture: refused "… is not in this plant"; R252).
_FOLD_T = str.maketrans({
    **{chr(c): "-" for c in (0x2010, 0x2011, 0x2012, 0x2013, 0x2014, 0x2015, 0x2212, 0x2043, 0xFE58,
                             0xFE63, 0xFF0D)},
    **{chr(c): " " for c in (0x00A0, 0x1680, 0x2000, 0x2001, 0x2002, 0x2003, 0x2004, 0x2005, 0x2006,
                             0x2007, 0x2008, 0x2009, 0x200A, 0x202F, 0x205F, 0x3000)},
    **{chr(c): "" for c in (0x00AD, 0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF)},
})


def fold_text(s: Any) -> str:
    """The text with Unicode dashes / hyphens folded to "-", odd spaces to " ", and soft hyphens
    and zero-width characters removed (see _FOLD_T)."""
    return str(s if s is not None else "").translate(_FOLD_T)


class Spend:
    """Where one request's seconds went, so a slow draft can be explained rather than guessed at.

    Lives here because BOTH engines need it and this package's standing rule is that a shared
    helper is defined once - the display engine deliberately has no unit classifier and no
    threshold reader of its own, and a second copy of this would be the same mistake.

    Reached through a context variable, never passed down: an earlier attempt threaded a recorder
    as a parameter and had to edit call sites in three functions, two of which did not have it in
    scope. Both NameErrors were swallowed - one by `except Exception: index = None`, which quietly
    emptied a plant index, and one by a drafting loop's handler, which reported the local model as
    unavailable. A measurement that can change what it measures is worse than no measurement, so
    `spent` below cannot raise."""

    __slots__ = ("ground_s", "model_s", "validate_s", "evidence_s", "suggest_s",
                 "calls", "slowest_call_s")

    def __init__(self) -> None:
        self.ground_s = self.model_s = self.validate_s = self.evidence_s = 0.0
        # `suggest_s` is the display engine's refusal path and nothing else. `_suggest_semantic`
        # reaches `llm_runtime.call_ollama_embeddings` - a NETWORK call, on the way to telling the
        # tester "I could not draw that". It was untimed, on an answer that carried no breakdown
        # at all, so "why was that refusal slow" had two blind spots stacked on each other. It
        # gets its own name rather than folding into model_s: hidden inside the number everyone
        # already reads, an embedding call nobody knew was there would stay unknown.
        self.suggest_s = 0.0
        self.calls = 0
        self.slowest_call_s = 0.0

    def add(self, what: str, took: float) -> None:
        setattr(self, what, getattr(self, what) + took)
        if what == "model_s":
            self.calls += 1
            self.slowest_call_s = max(self.slowest_call_s, took)

    def as_dict(self, total_s: float, include: Sequence[str] = ()) -> Dict[str, Any]:
        """The phases, plus whatever time none of them accounts for.

        `include` names the phases this engine HAS. The display engine never calls PremHist's
        validate, so reporting validate_s: 0 for it would read as "that step was instant" rather
        than "there is no such step"."""
        keys = tuple(include) or ("ground_s", "model_s", "validate_s", "evidence_s")
        known = sum(getattr(self, k) for k in keys)
        out: Dict[str, Any] = {k: round(getattr(self, k), 2) for k in keys}
        out["other_s"] = round(max(0.0, total_s - known), 2)
        out["slowest_call_s"] = round(self.slowest_call_s, 2)
        return out


SPEND: "contextvars.ContextVar[Optional[Spend]]" = contextvars.ContextVar(
    "premhist_spend", default=None)


def spent(what: str, took: float) -> None:
    """Record `took` seconds against `what`. NEVER raises, for the reason in Spend."""
    try:
        sp = SPEND.get()
        if sp is not None:
            sp.add(what, took)
    except Exception:                                # noqa: BLE001
        pass


def name_key(s: Any) -> str:
    return " ".join(fold_text(s).split()).casefold()


def stem(w: str) -> str:
    w = w.casefold().strip("'’.-_")
    w = re.sub(r"'s$|’s$", "", w)
    if w in _SYN:
        return _SYN[w]
    if len(w) > 4 and w.endswith("ies"):
        w = w[:-3] + "y"
    elif len(w) > 4 and w.endswith("es") and w[:-2].endswith(("ss", "sh", "ch", "x")):
        w = w[:-2]
    elif len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        w = w[:-1]
    return _SYN.get(w, w)


def _norm_text(text: str) -> str:
    t = re.sub(r"\bset[\s-]*points?\b", "setpoint", fold_text(text or ""), flags=re.I)
    return t


def tokens(text: str) -> List[str]:
    """The request's words (raw, in order; punctuation trimmed)."""
    return [m.group(0).strip("'’.-_") for m in _WORD.finditer(_norm_text(text)) if m.group(0).strip("'’.-_")]


def stems(text: str) -> List[str]:
    return [stem(w) for w in tokens(text)]


def _name_tokens(name: str) -> List[str]:
    return [stem(w) for w in re.split(r"[^A-Za-z0-9]+", _norm_text(name or "")) if w]


def _distinct_tokens(name: str) -> List[str]:
    """The identifying tokens of an element name: those with a digit AND something that is not a
    digit ("P-503", "T-301", "MCC-201", "2A").

    A BARE number is not identifying. It used to count, so an element named the way real sites
    name things - "Unit 1 Boiler", "Line 2 Pump", "Boiler 3" - was "named by" any request that
    happened to contain that digit: "the average steam flow over the last 1 hour" matched
    Unit 1 Boiler, and step 1 of plan_scope then proposed that one element's scope, with the
    reason "the request names Unit 1 Boiler". Every request mentioning a period, a threshold or a
    count hit this. The cost of the fix is that such an element is no longer found by its number
    alone; it is still found by a tag, an attribute or its template."""
    return [w for w in re.findall(r"[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*", fold_text(name or ""))
            if re.search(r"\d", w) and not w.isdigit()]


def _plural(name: Optional[str]) -> str:
    n = str(name or "elements").strip()
    return n if n.lower().endswith("s") else n + "s"


def _plural_last(name: Optional[str]) -> str:
    w = (name or "").split()
    if not w:
        return "elements"
    last = w[-1].lower()
    return last if last.endswith("s") else last + "s"


async def _g(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    res = await asyncio.to_thread(fn, *args, **kwargs)
    if inspect.isawaitable(res):
        res = await res
    return res


# ── the plant index ───────────────────────────────────────────────────

MAX_STATIC_TEXT = 300              # characters of a static attribute's value kept on the index


def _static_text(v: Any) -> Optional[str]:
    """The human text of a lossless attribute value (API.md §9.1: `{kind, text, bits?}`), or None.

    Written against the FORM rather than one `kind`, because the same field is served as
    `{"kind": "string", "text": "Acme Pumps"}`, as `{"kind": "f64", "text": "75", "bits": …}`, and
    (on some builds) as a bare string. A reference to another asset is text in any of them, and
    `asset_links` only follows a value that resolves to a real element, so reading one shape too
    many costs nothing and reading one too few would lose a plant's topology."""
    if isinstance(v, str):
        return v[:MAX_STATIC_TEXT]
    if not isinstance(v, dict):
        return None
    for k in ("text", "value", "string"):
        got = v.get(k)
        if isinstance(got, str) and got:
            return got[:MAX_STATIC_TEXT]
    return None


class Element:
    __slots__ = ("id", "name", "path", "parent", "template", "template_name", "attrs")

    def __init__(self, d: Dict[str, Any]) -> None:
        self.id: int = int(d["id"])
        self.name: str = str(d.get("name") or "")
        self.path: str = str(d.get("path") or "")
        self.parent: Optional[int] = d.get("parent") if isinstance(d.get("parent"), int) else None
        self.template: Optional[int] = d.get("template") if isinstance(d.get("template"), int) else None
        self.template_name: Optional[str] = d.get("template_name") or None
        # attr name -> {kind, units, tag: {dataset, name, eng_units, point_type} | None}
        self.attrs: Dict[str, Dict[str, Any]] = {}
        for a in d.get("attributes") or []:
            if not isinstance(a, dict) or not a.get("name"):
                continue
            v = a.get("value") if isinstance(a.get("value"), dict) else {}
            tag = v.get("tag") if v.get("kind") == "tag" and isinstance(v.get("tag"), dict) else None
            self.attrs[str(a["name"])] = {
                "kind": v.get("kind"), "units": a.get("units"),
                "tag": ({"dataset": tag.get("dataset"), "name": tag.get("name"),
                         "eng_units": tag.get("eng_units"), "point_type": tag.get("point_type")}
                        if tag and not v.get("missing") and tag.get("name") else None),
                # The value's own text, which used to be dropped here. A site that models plant
                # topology at all models it in an attribute like "Discharges To" — so throwing the
                # value away meant PremHist served the only record of what joins what and nothing
                # read it. `asset_links` reads it; everything else still uses `kind` and `units`.
                # the RAW value, not the normalised `v`: a build that serves a static as a bare
                # string ("value": "/Plant/Tank T-2") rather than `{kind, text}` has `v` == {}
                # above, and its topology would be invisible. Reading the raw field changes
                # nothing else - `kind`, `units` and `tag` are untouched.
                "value": None if tag else _static_text(a.get("value"))}


class Template:
    __slots__ = ("id", "name", "attrs", "elements")

    def __init__(self, d: Dict[str, Any]) -> None:
        self.id: int = int(d["id"])
        self.name: str = str(d.get("name") or "")
        self.attrs: List[Dict[str, Any]] = [a for a in d.get("attributes") or []
                                            if isinstance(a, dict) and a.get("name")]
        self.elements: List[int] = []


def _majority_tag(bound: Sequence[Tuple["Element", Dict[str, Any]]],
                  declared: Any) -> Tuple[Any, Any]:
    """The (units, point_type) MOST of these bindings report, not the first one's.

    Ties are broken on the text so the answer never depends on the order elements came back in -
    which is the whole point: an attribute bound in two units used to answer differently
    depending on which asset the historian listed first."""
    counts: Dict[Tuple[Any, Any], int] = {}

    def _hashable(x: Any) -> Any:
        """A tag field holds whatever the historian put there. A list or a dict reaching this
        dict key raised "unhashable type", and the drafting guard served that as a refusal."""
        return x if isinstance(x, (str, int, float, bool, type(None))) else str(x)

    for _e, tg in (bound if isinstance(bound, list) else []):
        t = tg if isinstance(tg, dict) else {}
        key = (_hashable(t.get("eng_units") or declared), _hashable(t.get("point_type")))
        counts[key] = counts.get(key, 0) + 1
    if not counts:
        return declared, None
    best = max(counts.items(), key=lambda kv: (kv[1], str(kv[0][0] or ""), str(kv[0][1] or "")))
    return best[0]


class PlantIndex:
    def __init__(self) -> None:
        self.templates: List[Template] = []
        self.elements: Dict[int, Element] = {}
        self.points: List[Dict[str, Any]] = []
        self.sites: List[Dict[str, Any]] = []
        # Peer relations (`asset_links.LinkGraph`), which PremHist's asset model does not hold:
        # containment is its only edge. Empty when nothing declares a topology, which is the
        # common case and is not an error.
        self.links: Any = None
        self.truncated = False
        self.reads = 0
        # A memo of the unit tally and the standard, which are pure functions of the fields
        # above. The index is READ-ONLY by contract and shared between concurrent requests, and
        # this does not weaken that: nothing here changes what the index reports, only how often
        # it is worked out. Two requests computing it at once get the same answer and the last
        # assignment wins, so no lock is needed. Keyed by the classifier because callers pass
        # their own. An index is never mutated after build, so the memo is never invalidated -
        # anything that DOES start mutating a PlantIndex must clear this as well as copy.
        self._memo: Dict[Any, Any] = {}
        # Set by build_index: whether this index came from the cache and how old it was when it
        # was handed over. Never silent - a stale index would answer "this plant has no X" about
        # an asset added a minute ago, so the age travels with the index.
        self.from_cache = False
        self.cache_age_s = 0.0

    # what exists, as one lower-case text (absence checks)
    def universe(self) -> str:
        bits: List[str] = []
        for t in self.templates:
            bits.append(t.name)
            bits += [str(a.get("name")) for a in t.attrs]
        for e in self.elements.values():
            bits += [e.name, e.path] + list(e.attrs)
        for p in self.points:
            bits += [str(p.get("name") or ""), str(p.get("description") or "")]
        return " ".join(bits).casefold()

    def universe_stems(self) -> set:
        out: set = set()
        for w in re.findall(r"[A-Za-z][A-Za-z0-9]*", self.universe()):
            out.add(stem(w))
            out.add(w)
        return out

    def template(self, tid: Optional[int]) -> Optional[Template]:
        return next((t for t in self.templates if t.id == tid), None)

    def template_by_name(self, name: str) -> Optional[Template]:
        return next((t for t in self.templates if name_key(t.name) == name_key(name)), None)

    def members(self, t: Template) -> List[Element]:
        return [self.elements[i] for i in t.elements if i in self.elements]

    def common_parent(self, t: Template) -> Optional[Element]:
        """The one element every member of `t` hangs under directly (a rollup's home), or None."""
        ps = {e.parent for e in self.members(t)}
        if len(ps) == 1:
            p = next(iter(ps))
            if p is not None and p in self.elements:
                return self.elements[p]
        return None

    def bound(self, t: Template, attr: str) -> List[Tuple[Element, Dict[str, Any]]]:
        out = []
        for e in self.members(t):
            a = e.attrs.get(attr)
            if a and a.get("tag"):
                out.append((e, a["tag"]))
        return out

    def declared_only_rows(self) -> List[Dict[str, Any]]:
        """Template attributes nothing binds yet: their DECLARED units are all there is.

        `input_rows` emits a tag attribute only once an element binds it, so a plant that has
        been modelled but not yet wired contributed NOTHING to its own unit convention - and a
        plant halfway through commissioning contributed only the half that was wired. Where a
        tag IS bound, its engineering units are the truth and the declaration is not repeated
        here, so a disagreement between the two can never make the convention accept both."""
        out: List[Dict[str, Any]] = []
        for t in self.templates:
            for a in t.attrs:
                an = str(a["name"])
                if a.get("kind") == "static" or not a.get("units"):
                    continue
                if self.bound(t, an):
                    continue
                out.append({"name": an, "units": a.get("units"), "point_type": None,
                            "static": False, "where": t.name, "declared_only": True})
        return out

    def unit_disagreements(self, classify: Callable[[Any], Optional[str]],
                           cap: int = 50) -> List[Dict[str, Any]]:
        """Attributes whose DECLARED units are of a different kind than the tag bound to them.

        PremHist holds both and compares neither. `input_rows` silently takes the tag's, which is
        the right answer for drafting - the data really is in those units - but it means the
        asset model can say one thing and the historian another with nothing ever saying so. It
        matters twice over now: a person reading the model is misled, and the unit convention is
        learned from the tags, so a tag that correctly matches the DECLARATION on some other
        asset is the one that gets refused.

        Each: {attribute, template, declared, actual, element, tag}."""
        out: List[Dict[str, Any]] = []
        for t in self.templates:
            for a in t.attrs:
                if len(out) >= cap:
                    return out
                an = str(a["name"])
                dec = a.get("units")
                if not dec or a.get("kind") == "static":
                    continue
                try:
                    dc = classify(dec)
                except Exception:                    # noqa: BLE001
                    dc = None
                if not dc:
                    continue
                for e, tg in self.bound(t, an):
                    act = (tg or {}).get("eng_units")
                    if not act:
                        continue
                    try:
                        ac = classify(act)
                    except Exception:                # noqa: BLE001
                        ac = None
                    if ac and ac != dc:
                        out.append({"attribute": an, "template": t.name, "declared": str(dec),
                                    "actual": str(act), "element": e.path or e.name,
                                    "tag": str((tg or {}).get("name") or "")})
                        break                        # one report per attribute, not per element
        return out

    def _unit_tally(self, classify: Callable[[Any], Optional[str]]) -> Dict[str, Dict[str, Any]]:
        """Every unit each attribute name is actually seen in, across the plant.

        `input_rows` cannot answer this: it reports a template attribute from `bound[0]` only -
        the FIRST element that binds it - so an attribute read in two units looked like an
        attribute read in one, and which one depended on element order."""
        memo = self._memo.get(("unit_tally", classify))
        if memo is not None:
            return memo
        tally: Dict[str, Dict[str, Any]] = {}
        for t in self.templates:
            for a in t.attrs:
                an = str(a["name"])
                key = name_key(an)
                if not key:
                    continue
                seen: List[Tuple[Any, str, str]] = []
                bound = self.bound(t, an)
                if bound:
                    for e, tg in bound:
                        u = (tg or {}).get("eng_units")
                        if u:
                            seen.append((u, e.path or e.name, str((tg or {}).get("name") or "")))
                elif a.get("units"):
                    seen.append((a.get("units"), t.name, ""))
                if not seen:
                    continue
                slot = tally.setdefault(key, {"name": an, "by_class": {}, "total": 0, "rows": []})
                for u, where, tag in seen:
                    try:
                        c = classify(u)
                    except Exception:                # noqa: BLE001
                        c = None
                    if not c:
                        continue
                    slot["total"] += 1
                    b = slot["by_class"].setdefault(c, {"count": 0, "units": {}})
                    b["count"] += 1
                    b["units"][str(u)] = b["units"].get(str(u), 0) + 1
                    slot["rows"].append((c, str(u), where, tag))
        self._memo[("unit_tally", classify)] = tally
        return tally

    # How much evidence a standard needs before it is allowed to REFUSE anything. Two assets
    # agreeing and a third differing is 67% and was enough to enforce, which is far too thin: on
    # a plant with three level transmitters the odd one out is as likely to be the correct one.
    # Below this a standard is still REPORTED - it is the plant's own usage - but it refuses
    # nothing, and every unit in use stays acceptable.
    MIN_FIRM_TOTAL = 4

    def unit_standard(self, classify: Callable[[Any], Optional[str]],
                      min_share: float = 0.67) -> Dict[str, Dict[str, Any]]:
        """The unit each attribute name is SUPPOSED to be in on this plant.

        The convention was descriptive: whatever units were in use. So a plant with nine level
        transmitters in % and one mis-scaled in m would have accepted both, and the one that was
        wrong made the other nine unenforceable. A standard is normative - where one unit kind
        clearly dominates an attribute name, that is the standard and the rest are outliers,
        which is both a better convention and a plant finding in its own right.

        Deliberately needs no configuration: a standard nobody maintains is worse than none.
        Where usage is genuinely split - no kind reaching `min_share` - there is NO standard and
        every unit stays acceptable, because a plant that really does read a quantity two ways
        must not be told it is wrong.

        Each entry: {name, units, class, count, total, outliers: [{units, where, tag}]}."""
        out: Dict[str, Dict[str, Any]] = {}
        for key, slot in self._unit_tally(classify).items():
            total = slot["total"]
            if not total:
                continue
            best_c, best = max(slot["by_class"].items(), key=lambda kv: kv[1]["count"])
            if len(slot["by_class"]) > 1 and (best["count"] / float(total)) < min_share:
                continue                             # genuinely split: no standard to hold to
            unit = max(best["units"].items(), key=lambda kv: kv[1])[0]
            outliers = [{"units": u, "where": w, "tag": tg}
                        for c, u, w, tg in slot["rows"] if c != best_c]
            share = best["count"] / float(total)
            out[key] = {"name": slot["name"], "units": unit, "class": best_c,
                        "count": best["count"], "total": total, "outliers": outliers[:20],
                        "share": round(share, 3),
                        # One asset out of two hundred is a plant error worth chasing; one out of
                        # three is a coin toss. Both used to read the same.
                        # Thin evidence is only dangerous when it is CONTESTED. Three assets
                        # that all agree define the standard perfectly well; three where one
                        # differs is a coin toss over which is the mistake.
                        "firm": share >= min_share and (total >= self.MIN_FIRM_TOTAL
                                                        or not outliers)}
        return out

    def standard_rows(self, classify: Callable[[Any], Optional[str]]) -> List[Dict[str, Any]]:
        """Convention rows held to the standard: one row per attribute at the unit it is
        SUPPOSED to be in - and, for an attribute with NO standard, every unit it is seen in, so
        a plant that genuinely reads a quantity two ways is not told that one of them is wrong."""
        memo = self._memo.get(("standard_rows", classify))
        if memo is not None:
            return [dict(r) for r in memo]           # a copy: callers filter and extend these
        tally = self._unit_tally(classify)
        std = self.unit_standard(classify)
        rows: List[Dict[str, Any]] = []
        used = set()
        for key, slot in tally.items():
            used.add(key)
            if key in std and std[key].get("firm"):
                rows.append({"name": slot["name"], "units": std[key]["units"],
                             "point_type": None, "static": False, "where": "standard"})
                continue
            for u in dict.fromkeys(u for _c, u, _w, _t in slot["rows"]):
                rows.append({"name": slot["name"], "units": u, "point_type": None,
                             "static": False, "where": "no standard"})
        for r in list(self.input_rows()) + list(self.declared_only_rows()):
            if name_key(str(r.get("name") or "")) in used:
                continue
            rows.append(r)
        self._memo[("standard_rows", classify)] = [dict(r) for r in rows]
        return rows

    def tag_owner(self, tag_name: str) -> List[Tuple[Element, str]]:
        k = name_key(tag_name)
        out = []
        for e in self.elements.values():
            for an, a in e.attrs.items():
                if a.get("tag") and name_key(a["tag"].get("name")) == k:
                    out.append((e, an))
        return out

    def input_rows(self) -> List[Dict[str, Any]]:
        """What any calc in the plant could read: every template attribute bound somewhere (its tag's
        units and type), every static value, and every tag of the plant (a tag on no asset is still
        a measurement) — {name, units, point_type, static, where, description?}."""
        out: List[Dict[str, Any]] = []
        for t in self.templates:
            for a in t.attrs:
                an = str(a["name"])
                if a.get("kind") == "static":
                    out.append({"name": an, "units": a.get("units"), "point_type": None, "static": True,
                                "where": t.name})
                    continue
                b = self.bound(t, an)
                if b:
                    # NOT b[0]. Reporting the first element that binds the attribute made this
                    # row depend on element ORDER: an attribute read in two units looked like an
                    # attribute read in one, and which one was an accident of the plant's
                    # ordering. Every caller inherited that - the convention, the physics checks
                    # in `_plant_rows`, the point type. Take what MOST bindings say, ties broken
                    # on the unit text so the answer is the same on every run.
                    units, ptype = _majority_tag(b, a.get("units"))
                    out.append({"name": an, "units": units, "point_type": ptype,
                                "static": False, "where": t.name})
        for p in self.points:
            out.append({"name": str(p.get("name")), "units": p.get("eng_units"), "point_type": p.get("point_type"),
                        "static": False, "where": "tag", "description": p.get("description")})
        return out



# ── which guard said this ─────────────────────────────────────────────
#
# Every guard in this package writes a sentence into `notes` and that is the end of it. Nothing
# can count how often a rule fires, which means nobody knows which guards earn their place and
# which are noise - and the only honest way to find a false positive is in the field, not in a
# fixture I wrote. So each note carries the id of the rule that produced it.
#
# `Note` IS a str: it passes `in`, dedupe, `json.dumps` and every existing consumer unchanged,
# which is why the engines' note lists did not have to change shape. The id survives only
# in-process - a note read back from a log is an ordinary string - so the id is recorded onto
# the log line at the point the answer is assembled, while the objects are still in hand.
RULES: Dict[str, str] = {
    "threshold.unstated": "a limit the person did not state (calc body or chart)",
    "threshold.rule_band": "a display colour band whose threshold the person did not state",
    "state.absent": "a calc comparing against a state the tag never reports",
    "state.rule": "a display colour rule keyed on a state the tag never reports",
    "quantity.unrelated": "a request whose quantities this plant cannot relate (a temperature asked for in m3/h)",
    "convention.unit": "a binding in a unit this plant does not read that quantity in",
    "preference.name": "an attribute the plant names better for this quantity",
    "scope.collision": "a name several assets carry",
    "request.unused": "a word of the request the drafted display does not cover at all",
    "binding.no_match": "a binding that matched nothing on this plant",
    "scope.redrafted": "an accepted scope whose re-draft differs from the draft reviewed",
    "dataset.ambiguous": "a tag name that more than one dataset holds, named without one",
    "dataset.unknown": "a tag reference naming a dataset that does not hold it",
    "limits.sqc": "SQC chart limits that were not stated",
    "plant.truncated": "the plant is larger than one draft reads",
    "evidence.duplicate": "a draft that matches a calc this plant already has",
    "evidence.no_history": "a historian with no recorded history to check a draft against",
    "evidence.quiet_asset": "an asset nothing has been raised about in the window",
    "data.idle": "a dry run that ran cleanly and produced nothing",
}


# What a rule DOES about what it found, as against what it says. The display engine used to
# note almost everything, which made "note" the default by accident rather than by decision -
# and a note is the wrong answer for a part of a draft that can never work. A colour rule keyed
# on a state its tag does not report is not a doubt to raise with the person: that lamp cannot
# light, whatever anybody decides, and leaving it in is worse than having no rule at all because
# the operator believes a condition is covered.
#
#   note    the draft is usable; something is worth checking before it is saved
#   repair  a PART of the draft can never work: remove that part and say so
#   refuse  the draft as a whole is not usable; ask rather than guess
#
# Every registered rule declares its rung, and the suite checks that none is missing - which is
# the only thing stopping "note" from quietly becoming the default again.
ACTIONS: Dict[str, str] = {
    "threshold.unstated": "refuse",      # calc: asks for the number instead of inventing one
    "threshold.rule_band": "repair",     # display: the colour band is dropped
    "state.rule": "repair",              # display: the lamp can never light, so the rule goes
    "state.absent": "note",              # calc: the body is the person's, and it still runs
              # display: the lamp can never light, so the rule goes
    "quantity.unrelated": "refuse",      # the request combines quantities no calculation can relate
    "convention.unit": "note",
    "preference.name": "note",
    # A refusal carries no note - there is no draft to attach one to - so these two are
    # registered for the ladder's sake and never appear in the guard counts. The suite allows
    # that for "refuse" and for nothing else, which is what caught `scope.wide` describing a
    # rule that was never written.
    "scope.collision": "refuse",
    "request.unused": "note",            # the draft is usable; the person must know what it leaves out
    "binding.no_match": "note",
    "scope.redrafted": "note",      # the person must see that it is not what they read
    "dataset.ambiguous": "refuse",   # two datasets, different units: guessing is the bug
    "dataset.unknown": "refuse",
    "limits.sqc": "repair",              # the limits are dropped, the chart is kept
    "plant.truncated": "note",
    "evidence.duplicate": "note",
    "evidence.no_history": "note",
    "evidence.quiet_asset": "note",
    "data.idle": "note",
}


class Note(str):
    """A note that knows which rule wrote it. Everywhere else it is just a string."""

    __slots__ = ("rule",)

    def __new__(cls, text: Any, rule: str) -> "Note":
        s = super().__new__(cls, text)
        s.rule = rule
        return s


def note(rule: str, text: Any) -> "Note":
    """Make a tagged note. The rule must be registered, so a typo cannot invent a statistic."""
    if rule not in RULES:
        raise KeyError(f"unregistered note rule {rule!r}; add it to calc_scope.RULES")
    return Note(text, rule)


def rules_fired(notes: Any) -> List[str]:
    """The rule ids behind a list of notes, in order, deduplicated. Untagged notes are ignored -
    a note nothing claims is a note no statistic should count."""
    out: List[str] = []
    for n in notes or []:
        r = getattr(n, "rule", None)
        if isinstance(r, str) and r and r not in out:
            out.append(r)
    return out


def rule_notes(notes: Any, cap: int = 400) -> Dict[str, str]:
    """rule id -> WHAT THAT RULE ACTUALLY SAID, for the log.

    The id lives on the note OBJECT, and a log line holds plain strings - so `rules` and `notes`
    reach disk as two lists with the mapping between them thrown away. For a request with one
    note that is harmless. For a rule with more than one thing it can say, it loses the only part
    that matters.

    `evidence.no_history` is the case that showed it. The rule has two branches which mean
    opposite things - "this plant has no frame calc" and "this historian has stopped recording" -
    and the log recorded, 44 times, that the rule had fired. Which of the two was never written
    down, so the only way to ask was to grep the logs for a sentence fragment, and the first two
    attempts at that were both wrong about their own arithmetic.

    First id wins where a rule speaks twice in one request: this answers "what did it say", not
    "how many times".  Never raises; a log line must not be the reason a draft fails."""
    out: Dict[str, str] = {}
    try:
        for n in notes or []:
            r = getattr(n, "rule", None)
            if isinstance(r, str) and r and r not in out:
                t = str(n).strip()
                if t:
                    out[r] = t[:cap]
    except Exception:                                # noqa: BLE001
        return out
    return out


def plant_conventions(index: Any, classify: Any, min_override: int = 2,
                      cap: int = 60) -> List[Dict[str, Any]]:
    """What this plant reads each QUANTITY in - the question the guards actually ask.

    `unit_standard` answers it for an attribute NAME. The guards ask about a word: what is a
    "head" here, a "level", a "flow". Nothing reported that, although it decides whether a
    binding is accepted, questioned, or allowed to overrule the static vocabulary outright.

    The candidate words are the plant's OWN - every stem appearing in an attribute name - minus
    the ones that name an asset, because on a plant of pumps "pump" appears in every attribute
    and would be reported as a quantity read in whatever those pumps measure. Lives here, rather
    than in the selftest route that reports it, so that the suite can run the same code the
    route does instead of a copy of it that drifts."""
    from . import thresholds as _thr
    if index is None:
        return []
    try:
        rows = list(index.standard_rows(classify)) or list(index.input_rows())
    except Exception:                                # noqa: BLE001
        return []
    asset_words: set = set()
    try:
        for t in (index.templates or []):
            asset_words |= {w for w in stems(str(getattr(t, "name", "") or "")) if len(w) > 2}
        for e in list((index.elements or {}).values())[:_thr.MAX_SITE_ROWS]:
            asset_words |= {w for w in stems(str(getattr(e, "name", "") or "")) if len(w) > 2}
    except Exception:                                # noqa: BLE001
        pass
    seen: Dict[str, int] = {}
    for r in rows[:_thr.MAX_SITE_ROWS]:
        if not isinstance(r, dict) or not r.get("name"):
            continue
        for w in stems(str(r["name"])):
            if len(w) > 2 and w not in asset_words:
                seen[w] = seen.get(w, 0) + 1
    conv: List[Dict[str, Any]] = []
    for word in sorted(seen, key=lambda w: (-seen[w], w))[:cap]:
        classes, units, support = _thr.site_support(rows, word, classify)
        if support < 2 or not units:
            continue
        unanimous = len(classes) == 1
        conv.append({"quantity": word, "units": units[:4], "support": support,
                     "classes": sorted(classes), "unanimous": unanimous,
                     # The same three conditions `_missing_needs` applies before letting the
                     # plant overrule the vocabulary, reported rather than restated.
                     "can_override": bool(unanimous and support >= min_override)})
    conv.sort(key=lambda c: (-c["support"], c["quantity"]))
    return conv


def names_quantity(name: Any, quantity: Any) -> bool:
    """Whether an attribute's NAME carries the quantity's own word.

    Lifted out of `better_named`, which has always made this test as its first move, because the
    dimension guard now needs the same question: an attribute the plant literally named Head is
    the strongest endorsement there is that it holds a head, whatever unit it is read in."""
    want = {w for w in stems(str(quantity or "")) if len(w) > 2}
    if not want or not str(name or "").strip():
        return False
    return bool(want & set(_name_tokens(str(name))))


def better_named(rows: Iterable[Dict[str, Any]], quantity: str, bound: str,
                 cap: int = 3) -> List[str]:
    """Attributes of this plant whose NAME carries the quantity's word, when the thing actually
    bound does not.

    Units cannot separate a hardness from a salinity: ppm is ppm whichever it measures, so one
    `concentration` class covers both and a hardness read off an Outlet Salinity tag passes
    every unit check there is. The plant's own names can separate them. Empty when the binding
    already carries the word, or when the plant has nothing better to offer - both of which are
    the common case, and neither is worth a word."""
    want = {w for w in stems(str(quantity or "")) if len(w) > 2}
    if not want or not str(bound or "").strip():
        return []
    if names_quantity(bound, quantity):
        return []                                    # the binding carries the word itself
    out: List[str] = []
    for r in rows or []:
        if not isinstance(r, dict) or not r.get("name"):
            continue
        nm = str(r["name"])
        if name_key(nm) == name_key(bound) or nm in out:
            continue
        if want & set(_name_tokens(nm)):
            out.append(nm)
        if len(out) >= cap:
            break
    return out


def state_verdict(states: Any, wanted: Any) -> Optional[Tuple[str, Any]]:
    """Whether a tag can ever report the state something asks for.

    None when it can. ("case", exact) when only the spelling differs - worth naming rather than
    silently correcting, because if PremHist compares exactly then the difference is the bug.
    ("absent", [names]) when the tag reports states and this is not one: a rule or a calc keyed
    on it can never match, which is worse than having none, since it reads as covered.
    ("none", []) when the tag reports no states at all - a numeric tag, usually.

    Here rather than in either engine because both ask it. The display's colour rules had this
    check and the calc engine did not, which is the same split that hid the threshold rule, the
    convention and the standard in turn."""
    w = str(wanted or "").strip()
    if not w:
        return None
    have = [str(v) for v in states.values()] if isinstance(states, dict) and states else []
    if not have:
        return ("none", [])
    if w in have:
        return None
    same = [h for h in have if h.casefold() == w.casefold()]
    if same:
        return ("case", same[0])
    return ("absent", have)


def state_note(tag_name: str, wanted: str, verdict: Tuple[str, Any],
               point_type: str = "", resolved: bool = False) -> Optional[str]:
    """One sentence for a state nothing can report. Shared so both engines say the same thing.

    `resolved` says whether the caller actually READ the tag's point, as against failing to find
    it. Both used to arrive here as "no states" and both were answered with silence, because a
    digital tag that merely could not be looked up must not be accused of reporting nothing. The
    cost of conflating them was the case this check exists for: a digital tag with no state set
    configured, where a colour rule or a body comparison keyed on ANY state can never match, and
    nothing said so. A caller that cannot tell leaves `resolved` alone and gets the old silence.
    """
    kind, info = verdict
    if kind == "case":
        return f"{tag_name} reports that state as '{info}', not '{wanted}'"
    if kind == "none":
        pt = (point_type or "").strip().lower()
        if pt and pt != "digital":
            return (f"{tag_name} is a {pt} tag and reports no states, so '{wanted}' can never "
                    f"match")
        if resolved:
            return (f"{tag_name} is a {pt or 'digital'} tag with no state set configured, so "
                    f"'{wanted}' can never match - check its state set in PremHist")
        return None
    shown = ", ".join(f"'{h}'" for h in list(info)[:6])
    more = "" if len(info) <= 6 else f" and {len(info) - 6} more"
    return (f"{tag_name} reports {shown}{more}; '{wanted}' is not one of them, so that can "
            f"never match")



# ── the index cache ───────────────────────────────────────────────────
#
# Building the index costs one GET per template, one per element up to MAX_INDEX_ELEMENTS, one
# for the tag list and one for the sites: ~52 round trips on a QA-sized plant, ~300 on a real
# one. That was paid again on EVERY Describe request and every grounding preview, before the
# model was even asked - and it is time taken out of the same budget the repair loop cannot
# currently afford (one round at the shipped 120 s timeout already exceeds the 150 s budget).
#
# The index is read-only by contract: plan_scope, subjects, asset_map_lines, extra_points,
# source_scope and _index_rows all only read it. That is what makes one instance safe to share
# between concurrent requests. Anything added later that MUTATES a PlantIndex must copy first.
INDEX_TTL_S = 60.0          # env ORCH_PLANT_INDEX_TTL_S; 0 or less disables the cache entirely
_INDEX_CACHE_MAX = 4        # distinct (historian, user, cap) combinations kept


class _IndexEntry:
    __slots__ = ("index", "built_at", "lock", "catalog_version")

    def __init__(self) -> None:
        self.index: Optional[PlantIndex] = None
        self.built_at = 0.0
        self.lock = asyncio.Lock()
        # The asset catalog version this index was built from, when the ground could say.
        # None = unknown, and the TTL decides as it did before.
        self.catalog_version: Any = None


async def _catalog_version(ground: Any) -> Any:
    """The asset catalog's version counter, or None when this ground cannot say.

    One GET. Guarded in every direction: a ground without the method (an older install, a
    duck-typed test double), an unreachable historian, or a reply without a version all answer
    None, and None simply means "fall back to the TTL"."""
    fn = getattr(ground, "catalog", None)
    if not callable(fn):
        return None
    try:
        got = await _g(fn)
    except Exception:                                    # noqa: BLE001 - never fatal
        return None
    if not isinstance(got, dict):
        return None
    v = got.get("version")
    return v if v is not None else None


_INDEX_CACHE: Dict[Tuple[str, str, int], _IndexEntry] = {}
_INDEX_CACHE_LOCK = asyncio.Lock()
_INDEX_HITS = [0, 0]        # [hits, misses]


def index_ttl_s() -> float:
    """The cache lifetime, re-read per call so it can be changed without a restart."""
    raw = os.environ.get("ORCH_PLANT_INDEX_TTL_S")
    if raw is None or not str(raw).strip():
        return INDEX_TTL_S
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return INDEX_TTL_S


def _index_key(ground: Any, max_elements: int) -> Optional[Tuple[str, str, int]]:
    """A ground that does not say WHICH historian it reads is never cached: two such grounds
    could be different plants and would silently share one index."""
    base = getattr(ground, "base_url", None)
    if not isinstance(base, str) or not base:
        return None
    user = getattr(ground, "user", "")
    return (base, str(user or ""), int(max_elements))


def invalidate_index_cache(ground: Any = None) -> int:
    """Drop the cached index for one `ground`, or all of them. Returns how many were dropped.
    Call it after anything that changes the plant's assets."""
    if ground is None:
        n = len(_INDEX_CACHE)
        _INDEX_CACHE.clear()
        return n
    base = getattr(ground, "base_url", None)
    gone = [k for k in _INDEX_CACHE if base is not None and k[0] == base]
    for k in gone:
        del _INDEX_CACHE[k]
    return len(gone)


def index_cache_stats() -> Dict[str, Any]:
    """What the cache is holding, for /health and the diagnostics."""
    now = time.monotonic()
    return {
        "ttl_s": index_ttl_s(),
        "entries": sum(1 for e in _INDEX_CACHE.values() if e.index is not None),
        "hits": _INDEX_HITS[0], "misses": _INDEX_HITS[1],
        "ages_s": sorted(round(now - e.built_at, 1) for e in _INDEX_CACHE.values()
                         if e.index is not None),
        # Which catalog versions are held, so /health can show that the cache is keyed on the
        # plant rather than on the clock. `null` means the ground could not report one and the
        # TTL is deciding, which is worth being able to see.
        "catalog_versions": [e.catalog_version for e in _INDEX_CACHE.values()
                             if e.index is not None],
        "keyed_on": ("catalog version" if any(e.catalog_version is not None
                                              for e in _INDEX_CACHE.values() if e.index is not None)
                     else "ttl"),
    }



def peek_index(ground: Any, *, max_elements: Optional[int] = None) -> Optional[PlantIndex]:
    """The plant index ONLY when it is already cached and still fresh. Never builds, never reads.

    The display engine deliberately does not pay for an index: a topology most plants do not
    declare is not worth ~52 round trips on every display request. But when something in the same
    request has already built one, reading it costs nothing - and a plant's unit convention is
    far better learned from the whole plant than from the handful of elements one display happens
    to ground. So: take it if it is there, and go without if it is not."""
    try:
        ttl = index_ttl_s()
        if ttl <= 0:
            return None
        if max_elements is None:
            max_elements = index_max_elements()
        key = _index_key(ground, max_elements)
        if key is None:
            return None
        entry = _INDEX_CACHE.get(key)
        if entry is None or entry.index is None:
            return None
        if (time.monotonic() - entry.built_at) > ttl:
            return None
        return entry.index
    except Exception:                                # noqa: BLE001
        return None


async def build_index(ground: Any, *, max_elements: Optional[int] = None,
                      use_cache: bool = True) -> Optional[PlantIndex]:
    """The plant index, or None when `ground` cannot list templates (or a read fails).

    Cached for `index_ttl_s()` seconds per (historian, user, cap). A concurrent miss on the same
    key waits for the one build rather than starting a second: two Describe requests arriving
    together used to cost twice the round trips. `use_cache=False` always rebuilds.

    A failed build is never cached, so one unreachable moment does not poison the next minute.

    `max_elements` defaults to `index_max_elements()`, read here rather than baked into the
    signature so `ORCH_PLANT_INDEX_MAX` takes effect without a restart - and so the cache key
    carries the cap actually used, never a stale default."""
    if max_elements is None:
        max_elements = index_max_elements()
    ttl = index_ttl_s()
    key = _index_key(ground, max_elements) if use_cache else None
    if ttl <= 0 or key is None:
        _INDEX_HITS[1] += 1
        return await _build_index_uncached(ground, max_elements=max_elements)

    async with _INDEX_CACHE_LOCK:
        entry = _INDEX_CACHE.get(key)
        if entry is None:
            if len(_INDEX_CACHE) >= _INDEX_CACHE_MAX:       # evict the oldest build
                oldest = min(_INDEX_CACHE, key=lambda k: _INDEX_CACHE[k].built_at)
                del _INDEX_CACHE[oldest]
            entry = _IndexEntry()
            _INDEX_CACHE[key] = entry

    async with entry.lock:
        now = time.monotonic()
        # Read the version ONCE per call, and before any build. Prefer it over the clock: one GET
        # answers "has this plant changed" exactly, where a timer answers it wrongly in both
        # directions - an untouched plant was rebuilt every 60 s at ~52 round trips, and a plant
        # edited a second ago kept serving a stale index for the rest of the minute. The TTL stays
        # as the fallback for a ground that cannot report a version, and as a ceiling.
        #
        # BEFORE the build, deliberately: if the catalog changes while the index is being read,
        # the version recorded is the older one, so the next request sees a mismatch and rebuilds.
        # Reading it afterwards would stamp a half-old index as current.
        version = await _catalog_version(ground)
        if entry.index is not None:
            age = round(now - entry.built_at, 1)
            if version is not None and entry.catalog_version is not None:
                if version == entry.catalog_version:
                    _INDEX_HITS[0] += 1
                    return _handover(entry.index, True, age)
                # The plant changed: rebuild now, whatever the age.
            elif (now - entry.built_at) < ttl:
                _INDEX_HITS[0] += 1
                return _handover(entry.index, True, age)
        _INDEX_HITS[1] += 1
        idx = await _build_index_uncached(ground, max_elements=max_elements)
        if idx is None:
            # A failed build caches nothing. Drop the entry we reserved, so an unreachable
            # moment leaves no empty shell behind holding a key.
            async with _INDEX_CACHE_LOCK:
                if _INDEX_CACHE.get(key) is entry and entry.index is None:
                    del _INDEX_CACHE[key]
            return None
        entry.index = idx
        entry.built_at = time.monotonic()
        entry.catalog_version = version
        return _handover(idx, False, 0.0)


def _handover(idx: PlantIndex, from_cache: bool, age_s: float) -> PlantIndex:
    """The caller gets its own PlantIndex object, sharing the (read-only) dicts underneath.

    `from_cache` and `cache_age_s` describe THIS hand-over, not the index, so writing them onto
    the shared instance was wrong: a later cache hit rewrote them under an earlier caller that
    still held the same object, and its `from_cache` flipped to True retroactively. The copy also
    means a caller that breaks the read-only contract cannot poison what is cached."""
    out = copy.copy(idx)
    out.from_cache = from_cache
    out.cache_age_s = age_s
    return out


async def _read_elements(ground: Any, ids: Sequence[int]) -> List[Tuple[int, Any]]:
    """`[(id, element)]` for `ids`, read a batch at a time instead of one after another.

    This is what makes a large index cap usable. The reads were strictly serial - one `await` per
    element - so a 300-element plant cost 300 sequential round trips and a 2,000-element one was
    simply not worth attempting. They are independent GETs against a loopback historian, so
    running `index_readers()` of them at once turns that wait into a fraction of itself.

    Order is preserved, a read that fails yields `None` for that id rather than losing the batch,
    and the concurrency is bounded: the client is synchronous urllib on a thread each, and an
    unbounded fan-out would open a thread per element."""
    out: List[Tuple[int, Any]] = []
    if not ids:
        return out
    fn = getattr(ground, "element", None)
    if not callable(fn):
        return out
    width = max(1, index_readers())

    async def one(eid: int) -> Tuple[int, Any]:
        try:
            return eid, await _g(fn, int(eid))
        except Exception:
            return eid, None

    for i in range(0, len(ids), width):
        out.extend(await asyncio.gather(*(one(e) for e in ids[i:i + width])))
    return out


async def _build_index_uncached(ground: Any, *, max_elements: int = MAX_INDEX_ELEMENTS) -> Optional[PlantIndex]:
    """The reads themselves. build_index is the cached door in front of this."""
    tf = getattr(ground, "templates", None)
    if not callable(tf):
        return None
    idx = PlantIndex()
    try:
        tpls = await _g(tf) or []
        for d in tpls:
            if isinstance(d, dict) and isinstance(d.get("id"), int):
                idx.templates.append(Template(d))
        budget = max_elements
        parents: set = set()
        # Which template each element belongs to, decided before any element is read, so the
        # reads themselves can run in parallel without losing that association.
        want: Dict[int, Template] = {}
        for t in idx.templates:
            # Stop here too, not only in the inner loop: the inner `break` left this loop running,
            # so every remaining template still cost one template_elements GET for nothing.
            if budget <= 0:
                idx.truncated = True
                break
            ids = list(await _g(ground.template_elements, t.id) or [])
            for eid in ids:
                if budget <= 0:
                    idx.truncated = True
                    break
                try:
                    i = int(eid)
                except (TypeError, ValueError):
                    continue
                if i in want:          # an element on two templates is still one read
                    continue
                want[i] = t
                budget -= 1
        for eid, el in await _read_elements(ground, list(want)):
            idx.reads += 1
            if not isinstance(el, dict) or not isinstance(el.get("id"), int):
                continue
            t = want.get(eid)
            e = Element(el)
            if e.template is None and t is not None:
                e.template = t.id
                e.template_name = t.name
            idx.elements[e.id] = e
            if t is not None:
                t.elements.append(e.id)
            if e.parent is not None:
                parents.add(e.parent)
        missing = [p for p in sorted(parents) if p not in idx.elements][:max(0, budget)]
        for pid, el in await _read_elements(ground, missing):
            idx.reads += 1
            if isinstance(el, dict) and isinstance(el.get("id"), int):
                idx.elements[pid] = Element(el)
        sp = getattr(ground, "search_points", None)
        if callable(sp):
            try:
                idx.points = [p for p in await _g(sp, "", 1000) or [] if isinstance(p, dict) and p.get("name")]
            except Exception:
                idx.points = []
        sf = getattr(ground, "sites", None)
        if callable(sf):
            try:
                idx.sites = [s for s in (await _g(sf) or {}).get("sites") or [] if isinstance(s, dict)]
            except Exception:
                idx.sites = []
        idx.links = await _build_links(idx)
    except Exception:
        return None
    return idx


async def _build_links(idx: PlantIndex) -> Any:
    """The plant's peer relations, from the element attributes just read plus any declared file.

    Best effort and never fatal: a plant with no topology is the common case, and a broken
    `connections.json` must not cost the index. The file read is offloaded like every other read
    so the event loop is not blocked by it."""
    try:
        from . import asset_links as _al
    except Exception:
        return None
    try:
        path = await _g(_al.declared_path, _describe_dir())
        rows, err = await _g(_al.load_declared, path)
        return _al.build(idx.elements, rows, err)
    except Exception:
        try:
            return _al.build(idx.elements)        # the attributes alone still carry a topology
        except Exception:
            return None


def _describe_dir() -> Optional[str]:
    """The `describe/` directory this package sits in — where a `connections.json` would live."""
    try:
        return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    except Exception:
        return None


def link_focus(idx: Optional[PlantIndex], seeds: Iterable[Any], request: Any = "") -> List[Any]:
    """`seeds` widened by whatever the request asks about topology ("what feeds Tank 2" → the
    tank plus its inlets). Returns the seeds unchanged when the request asks nothing."""
    try:
        from . import asset_links as _al
        return _al.expand_focus(getattr(idx, "links", None) if idx is not None else None,
                                seeds, request)
    except Exception:
        return [s for s in seeds or ()]


def link_lines(idx: Optional[PlantIndex], focus: Optional[Iterable[Any]] = None,
               max_lines: Optional[int] = None) -> List[str]:
    """The CONNECTIONS block for a prompt, or `[]` when the plant declares no topology.

    `focus` is the element ids the request is about; the edges touching them come first and the
    rest are counted. Both engines ground through this, so a plant's topology reads identically
    in a calc prompt and a display prompt."""
    try:
        from . import asset_links as _al
    except Exception:
        return []
    g = getattr(idx, "links", None) if idx is not None else None
    if g is None:
        return []
    kw = {} if max_lines is None else {"max_lines": max_lines}
    try:
        return _al.lines(g, getattr(idx, "elements", {}) or {}, focus, **kw)
    except Exception:
        return []


def links_summary(idx: Optional[PlantIndex]) -> Dict[str, Any]:
    """What /health and the selftest report about the topology."""
    try:
        from . import asset_links as _al
        return _al.summary(getattr(idx, "links", None) if idx is not None else None)
    except Exception:
        return {"links": 0, "sources": [], "unresolved": 0, "truncated": False}


# ── asset context for specific tags ───────────────────────────────────

def tag_asset(idx: Optional[PlantIndex], tag_name: Any) -> Optional[str]:
    """"Pump P-501 | Bearing Temp" for a tag bound to an element's attribute (several: joined)."""
    if idx is None or not tag_name:
        return None
    own = idx.tag_owner(str(tag_name))
    if not own:
        return None
    return "; ".join(f"{e.name} | {a}" for e, a in own[:3])


def _hits(text: str, name: str) -> bool:
    """A request word names this name (stemmed, or an identifying token like P-503)."""
    req = set(stems(text))
    raw = {w.casefold() for w in tokens(text)}
    if any(w.casefold() in raw for w in _distinct_tokens(name)):
        return True
    toks = [w for w in _name_tokens(name) if w not in _GENERIC]
    return bool(toks) and any(w in req for w in toks)


def _names(text: str, name: str) -> bool:
    """The request names this element / tag itself (an identifying token such as P-503 or
    TI-401, or the whole name) — not merely its kind ("pump")."""
    raw = {w.casefold() for w in tokens(text)}
    if name_key(name) in name_key(text):
        return True
    return any(w.casefold() in raw for w in _distinct_tokens(name))


def asset_map_lines(idx: Optional[PlantIndex], request: str, *, max_lines: Optional[int] = None,
                    max_entries: int = MAX_ASSET_ENTRIES,
                    relevant_only: bool = False) -> Tuple[List[str], int, int]:
    """The compact asset map for a points-scope prompt → (lines, entries shown, entries in all).
    Lines whose template / attribute the request names come first; inside a line, the entries
    the request names are always shown, then the first ones up to `max_entries`. A larger store
    is summarized (R251): at most `max_lines` lines, and with `relevant_only` only the lines the
    request's words name — the rest is one "… and N more" line, never silent.

    `max_lines` defaults to `asset_map_lines_cap()` (env `ORCH_ASSET_MAP_LINES`); the caller that
    shrinks the prompt to fit a budget still passes its own, so the setting raises the ceiling
    without taking that away."""
    if max_lines is None:
        max_lines = asset_map_lines_cap()
    if idx is None:
        return [], 0, 0
    groups: List[Tuple[int, str, List[str], int]] = []
    shown_n = total_n = 0
    for t in idx.templates:
        parent = idx.common_parent(t)
        for a in t.attrs:
            an = str(a["name"])
            b = idx.bound(t, an)
            if not b:
                continue
            total_n += len(b)
            named = [(e, tag) for e, tag in b if _names(request, e.name) or _names(request, str(tag.get("name")))]
            rest = [(e, tag) for e, tag in b if (e, tag) not in named]
            pick = named + rest[:max(0, max_entries - len(named))]
            more = len(b) - len(pick)
            units = b[0][1].get("eng_units") or a.get("units")
            head = (f"- {t.name} | {an} ({len(b)} of {len(idx.members(t))} {_plural_last(t.name)} have a tag"
                    + (f", under {parent.path}" if parent else "") + (f"; {units}" if units else "") + "): ")
            ents = ", ".join(f"{tag.get('name')} = {e.name}" for e, tag in pick)
            if more:
                ents += f", … {more} more in the same pattern"
            score = (2 if _hits(request, an) else 0) + (1 if _hits(request, t.name) else 0) + (1 if named else 0)
            groups.append((score, f"{t.name}|{an}", [head + ents], len(pick)))
    groups.sort(key=lambda g: -g[0])
    keep = [g for g in groups if g[0] > 0 or not relevant_only][:max(0, max_lines)]
    lines: List[str] = []
    for g in keep:
        lines += g[2]
        shown_n += g[3]
    if len(groups) > len(keep):
        lines.append(f"- … and {len(groups) - len(keep)} more template attributes with tags (not shown)")
    return lines, shown_n, total_n


def extra_points(idx: Optional[PlantIndex], request: str, have: Iterable[Any]) -> List[Dict[str, Any]]:
    """Tags whose ASSET the request names (attribute / element / template) although their own name
    and description do not: "bearing temperature" finds SIM-TI-401.PV (Pump P-501 | Bearing Temp)."""
    if idx is None:
        return []
    seen = {name_key(x) for x in have}
    by_name = {name_key(p.get("name")): p for p in idx.points}
    out: List[Dict[str, Any]] = []
    scored: List[Tuple[int, str]] = []
    for t in idx.templates:
        for a in t.attrs:
            an = str(a["name"])
            for e, tag in idx.bound(t, an):
                s = _attr_strength(an, request)
                if s == 0:
                    continue
                s += 1 if _hits(request, t.name) else 0
                s += 2 if _hits(request, e.name) else 0
                scored.append((-s, str(tag.get("name"))))
    for _s, n in sorted(scored):
        k = name_key(n)
        if k in seen or k not in by_name:
            continue
        seen.add(k)
        out.append(by_name[k])
        if len(out) >= MAX_EXTRA_POINTS:
            break
    return out


# ── what the request is about ─────────────────────────────────────────

def _attr_strength(attr: str, request: str, point_type: Optional[str] = None) -> int:
    """1 + the number of its words when every word of the attribute is in the request (stemmed:
    "Bearing Temp" = 3 beats "Temperature" = 2 for "bearing temperature"), 2 when (digital) an
    activity word names a state attribute, 1 when only its head word is; 0 = no."""
    req = set(stems(request))
    toks = [w for w in _name_tokens(attr) if w]
    if not toks:
        return 0
    if all(w in req for w in toks):
        return 1 + len(toks)
    is_state = (str(point_type or "").lower() == "digital" or any(w in ("state", "status") for w in toks))
    if is_state and req & _ACTIVITY:
        return 2
    if toks[-1] in req and toks[-1] not in _GENERIC:
        return 1
    return 0


class Subject:
    def __init__(self, template: Template, attrs: List[str], name_hit: bool, score: int) -> None:
        self.template = template
        self.attrs = attrs
        self.name_hit = name_hit
        self.score = score


def _template_point_type(idx: PlantIndex, t: Template, attr: str) -> Optional[str]:
    b = idx.bound(t, attr)
    return _majority_tag(b, None)[1] if b else None


def subjects(idx: PlantIndex, request: str) -> List[Subject]:
    """Templates the request is about, best first: +3 when a word names the template (its last
    word, "pump", or its whole name), +2 / +1 per attribute it names strongly / by its head word.
    An attribute counts only when some element of the template has a tag (or it is static)."""
    req = set(stems(request))
    out: List[Subject] = []
    for t in idx.templates:
        if not t.elements:
            continue                                  # a template with no element runs nowhere
        nt = _name_tokens(t.name)
        name_hit = bool(nt) and (nt[-1] in req or all(w in req for w in nt))
        attrs: List[str] = []
        score = 3 if name_hit else 0
        # R250: each further word of the template's name the request says ("feed" in "each feed
        # pump") makes it the better subject — two pump templates no longer tie on "pump".
        if name_hit:
            score += sum(1 for w in nt[:-1] if w in req and w not in _GENERIC)
        for a in t.attrs:
            an = str(a["name"])
            if a.get("kind") != "static" and not idx.bound(t, an):
                continue
            s = _attr_strength(an, request, _template_point_type(idx, t, an))
            if s:
                attrs.append(an)
                score += s
        if score > 0:
            out.append(Subject(t, attrs, name_hit, score))
    out.sort(key=lambda s: (-s.score, s.template.name))
    return out


def named_elements(idx: PlantIndex, request: str) -> List[Element]:
    """Elements the request names by an identifying token ("P-503", "T-301", "MCC-201")."""
    raw = {w.casefold() for w in tokens(request)}
    out = []
    for e in idx.elements.values():
        d = [w.casefold() for w in _distinct_tokens(e.name)]
        if d and any(w in raw for w in d):
            out.append(e)
    return out


MAX_NAME_CHOICES = 6


def collided_token(els: Sequence[Element], request: str) -> Optional[str]:
    """The identifying token the request used that MORE THAN ONE of these elements carries -
    "PS-100" when two trains both name their station that. None when they collided on nothing
    in common (different tokens of the same request each hitting one element)."""
    raw = {w.casefold() for w in tokens(request)}
    counts: Dict[str, int] = {}
    for e in els:
        for w in _distinct_tokens(e.name):
            if w.casefold() in raw:
                counts[w] = counts.get(w, 0) + 1
    hits = [w for w, n in counts.items() if n > 1]
    return sorted(hits, key=lambda w: (-counts[w], w))[0] if hits else None


def named_tags(idx: PlantIndex, request: str) -> List[str]:
    """Tags the request names, whole or by a dotted / hyphenated segment run ("TI-401")."""
    out = []
    for w in tokens(request):
        if not re.search(r"\d", w) or len(w) < 4:
            continue
        rx = re.compile(r"(^|[-_.])" + re.escape(w) + r"($|[-_.])", re.I)
        for p in idx.points:
            n = str(p.get("name") or "")
            if n.casefold() == w.casefold() or rx.search(n):
                out.append(n)
    return list(dict.fromkeys(out))


_ACROSS_RE = re.compile(r"\b(across|combined|altogether|overall|all together|in total|whole|entire|"
                        r"of any|any of the|of all|sum of all|total of all|how many|number of (?:the )?\w+s (?:that|which)? ?"
                        r"(?:are|is|were))\b", re.I)


def intent(request: str, subj: Subject) -> str:
    """'per' (a value for each element), 'across' (one value over all of them), 'ambiguous'
    ("for all pump bearings"), or 'plain' (no plural, no each / all: the element at hand)."""
    t = _norm_text(request)
    nt = _name_tokens(subj.template.name)
    noun = nt[-1] if nt else ""
    words = tokens(t)
    st = [stem(w) for w in words]
    low = [w.casefold() for w in words]
    across = bool(_ACROSS_RE.search(t))
    per = False
    for i, w in enumerate(low):
        if w in ("each", "every", "per", "by", "individual", "individually", "respective"):
            nxt = [st[j] for j in range(i + 1, min(i + 4, len(st))) if low[j] not in ("the", "a", "an")]
            if nxt and noun and nxt[0] == noun:
                per = True
            elif nxt and nxt[0] not in _TIME_NOUNS and low[i] in ("each", "every") and \
                    any(x == noun for x in nxt[:2]):
                per = True
    if re.search(r"\b(each|every)\s+(one|of them)\b", t, re.I):
        per = True
    if per and not across:
        return "per"
    if across and not per:
        return "across"
    if per and across:
        return "ambiguous"
    has_all = bool(re.search(r"\ball\b", t, re.I))
    plural = any(w.casefold().endswith("s") and not re.search(r"['’]s$", w) and stem(w) == noun
                 and w.casefold() != noun for w in words)
    if has_all:
        return "ambiguous"
    if plural:
        return "ambiguous"
    return "plain"


# ── refusals the whole plant decides ─────────────────────────────────

_NOT_A_CALC_RE = re.compile(r"\b(e-?mail|text me|sms|send (?:me |a |an )?(?:message|notification|email|text)|"
                            r"notify me|call me|page me|tweet|post (?:it|to)|slack)\b", re.I)
_SHIFT_RE = re.compile(r"\b(per|each|every|by|this|last|previous|the|of the|end of|start of)\s+shifts?\b|"
                       r"\bshift (?:total|average|avg|max|min|count|report)\b", re.I)
# Equipment a request may be about ("the compressors", "combustion turbine output"): when the plant
# mentions it nowhere, the request is about equipment this plant does not have (R243). A closed
# list on purpose — an unknown word (a synonym such as "fill", "throughput") is left to the model,
# which can map it to what exists; only a named piece of equipment that is absent is refused here.
_EQUIPMENT = frozenset("""compressor boiler turbine chiller blower conveyor kiln reactor exchanger generator
mixer agitator dryer furnace separator centrifuge extruder crusher evaporator condenser heater oven
transformer inverter scrubber cyclone thickener clarifier digester aerator silo hopper engine fan
gearbox spindle press robot""".split())


def _absent(word: str, uni: set) -> bool:
    w = word.casefold()
    return w not in uni and stem(w) not in uni and w.rstrip("s") not in uni


def plant_refusal(idx: PlantIndex, request: str) -> Optional[Dict[str, str]]:
    """{topic, reason} when the whole plant cannot serve the request (no model call), else None."""
    if _NOT_A_CALC_RE.search(request):
        return {"topic": "a message", "reason": (
            "A calc can't send an email or a message — it computes values and writes them to tags. "
            "You could compute a flag (1 when it happens, else 0) and let an alarm or the Command "
            "Center watch that tag.")}
    if _SHIFT_RE.search(request) and idx.sites and not any(
            isinstance(s.get("shifts"), dict) and s["shifts"].get("days") for s in idx.sites):
        return {"topic": "a shift value", "reason": (
            "This plant has no shift pattern, so a calc can't run per shift — set the shifts under "
            "Sites first, or ask per hour, per day, or every 8 or 12 hours instead.")}
    # The two checks below refuse the request outright, before any model call, on the grounds that
    # a word appears NOWHERE in the plant. That is only sound over a COMPLETE index. Past
    # MAX_INDEX_ELEMENTS the element reads stop (idx.truncated), so an element named
    # "Compressor C-401" beyond the cap was never seen and "This plant has no compressor" would be
    # a flat falsehood - stated to the user as settled fact. An absence check over partial data is
    # not an absence check, so on a truncated index these are skipped and the request goes to the
    # model, which can still answer "not in this plant" from the grounding it is shown.
    if idx.truncated:
        return None
    uni = idx.universe_stems()
    words = tokens(request)
    low = [w.casefold() for w in words]
    # Does the request name anything this plant DOES have? If so, an absent medium is a qualifier
    # on a quantity that exists, not the subject: a tank farm whose tanks carry a "Level" can
    # answer "the average water level in each tank" perfectly well even though nothing anywhere is
    # called water. Without this, that request - and "the oil temperature", and "the air
    # temperature in the tank farm" - was refused outright, with no model call, as "This plant has
    # no data about water". That is the shape of the complaint this module was written to fix.
    # calc_authoring._no_data_reason already applies exactly this test before it says the same
    # thing; plant_refusal did not.
    present = [w for w in low
               if len(w) >= 4 and w not in _GENERIC and (w in uni or stem(w) in uni)]
    # A medium the plant mentions nowhere, AND nothing else in the request it has either
    # ("the steam flow" at a plant with neither steam nor flow): it is about data it lacks.
    for w in low:
        if w in _MEDIA and _absent(w, uni) and not present:
            return {"topic": w, "reason": f"This plant has no data about {w} — none of its tags, templates "
                                          f"or elements mentions {w}."}
    # Equipment the plant mentions nowhere ("bearing temperature of the compressors").
    for w in words:
        st = stem(w)
        if st in _EQUIPMENT and _absent(w, uni):
            return {"topic": w.casefold(), "reason": f"This plant has no {w.casefold()} — none of its tags, "
                                                     f"templates or elements mentions {st}."}
    return None


# ── the scope plan ────────────────────────────────────────────────────

def scope_key(scope: Optional[Dict[str, Any]]) -> Optional[Tuple[str, Any]]:
    if not isinstance(scope, dict) or len(scope) != 1:
        return None
    k = next(iter(scope))
    if k == "points":
        return ("points", (scope["points"] or {}).get("site", 1) if isinstance(scope["points"], dict) else 1)
    return (k, scope[k])


def label_of(idx: Optional[PlantIndex], scope: Optional[Dict[str, Any]],
             template: Optional[Template] = None) -> str:
    """How a person reads a scope: "each Centrifugal Pump (10 pumps)", "one value across all
    Centrifugal Pumps (on /Pump Station)", "/Pump Station/Pump P-503 only", "specific tags"."""
    k = scope_key(scope)
    if k is None:
        return "no scope yet"
    if k[0] == "points":
        return "specific tags (site default)" if k[1] == 1 else f"specific tags (site {k[1]})"
    if idx is None:
        return f"{k[0]} {k[1]}"
    if k[0] == "template":
        t = idx.template(k[1])
        if t is None:
            return f"template {k[1]}"
        n = len(t.elements)
        # A template's name is whatever the historian returned. `t.name.split()[-1]` raises on a
        # blank name and `.split` raises on a number or a dict, and either took down the draft -
        # served, until r47, as an ordinary "I could not draft that". Found once the grounding
        # preview stopped caching an index built from different data than the one being drafted
        # against, which had been hiding it.
        nm = t.name if isinstance(t.name, str) and t.name.strip() else ""
        if not nm:
            return f"each template {k[1]} ({n})"
        return f"each {nm} ({n} {_plural_last(nm) if n != 1 else nm.split()[-1].lower()})"
    e = idx.elements.get(k[1])
    if e is None:
        return f"element {k[1]}"
    if template is None:
        # An element that is the home of a template's members reads as "one value across" them.
        template = next((t for t in idx.templates if t.elements and idx.common_parent(t) is e), None)
    if template is not None:
        return f"one value across all {_plural(template.name)} (on {e.path})"
    return f"{e.path} only"


def _choice(idx: PlantIndex, scope: Dict[str, Any], why: str, template: Optional[Template] = None) -> Dict[str, Any]:
    return {"scope": scope, "label": label_of(idx, scope, template), "why": why}


def _why_subject(idx: PlantIndex, subj: Subject, request: str) -> str:
    t = subj.template
    members = idx.members(t)
    parent = idx.common_parent(t)
    attrs = [a for a in subj.attrs]
    bound = [len(idx.bound(t, a)) for a in attrs if idx.bound(t, a)]
    where = f" under {parent.path}" if parent else ""
    if attrs:
        a_txt = " and ".join(f"'{a}'" for a in attrs[:3])
        k = min(bound) if bound else len(members)
        return (f"{a_txt} {'is an attribute' if len(attrs) == 1 else 'are attributes'} of {t.name}, with a tag "
                f"on {k} of its {len(members)} {_plural_last(t.name)}{where}")
    return f"the request is about {_plural_last(t.name)}: {len(members)} {t.name} element(s){where}"


class Plan:
    """kind: None (draft in the scope given), 'propose' (one scope that fits better, drafted for the
    person to confirm), 'choose' (two readings: the person picks), 'refuse'."""

    def __init__(self, kind: Optional[str] = None, **kw: Any) -> None:
        self.kind = kind
        self.proposal: Optional[Dict[str, Any]] = kw.get("proposal")
        self.choices: List[Dict[str, Any]] = kw.get("choices") or []
        self.refusal: Optional[Dict[str, str]] = kw.get("refusal")
        self.note: Optional[str] = kw.get("note")


def _fits(idx: PlantIndex, scope: Dict[str, Any], targets: Sequence[Dict[str, Any]]) -> bool:
    k = scope_key(scope)
    return any(scope_key(t) == k for t in targets)


def plan_scope(request: str, scope: Optional[Dict[str, Any]], idx: Optional[PlantIndex]) -> Plan:
    """The scope that fits the request (R240). Never silent: a different scope is a proposal or a
    question, decided only from the request's words and what exists."""
    if idx is None:
        return Plan()
    ref = plant_refusal(idx, request)
    if ref is not None:
        return Plan("refuse", refusal=ref)
    cur = scope_key(scope)
    # 1. A named element ("pump P-503", "tank T-301", "MCC-201") with what the request reads.
    els = named_elements(idx, request)
    if len(els) == 1:
        e = els[0]
        target = {"element": e.id}
        if cur == ("element", e.id):
            return Plan()
        return Plan("propose", proposal=_choice(idx, target, f"the request names {e.name}"))
    if len(els) > 1:
        # R241: an identifying tag that SEVERAL assets carry is a question, not a plant-wide
        # calc. Two mirrored trains both naming their station PS-100 is ordinary plant practice,
        # and this branch did not exist - so step 1 fell through to the template logic and "the
        # flow deviation of PS-100" came back as a proposal for "each Pump Station (2 stations)",
        # with nothing said about the collision. A specific reference must not widen in silence.
        if cur is not None and cur[0] == "element" and any(e.id == cur[1] for e in els):
            return Plan()                            # already on one of them: nothing to ask
        shown = sorted(els, key=lambda e: (str(e.path or e.name or ""), e.id))[:MAX_NAME_CHOICES]
        tok = collided_token(els, request)
        why = (f"the request names {tok}, which {len(els)} assets carry" if tok
               else f"the request names {len(els)} assets")
        note = None
        if len(els) > len(shown):
            note = (f"{len(els)} assets carry that name; the first {len(shown)} are offered - "
                    f"name a path to pick another")
        return Plan("choose", choices=[_choice(idx, {"element": e.id}, why) for e in shown],
                    note=note)
    # 2. A tag named literally ("TI-401"): specific tags fit, or the one element it is bound on.
    tags = named_tags(idx, request)
    if tags and not els:
        if cur is not None and cur[0] == "points":
            return Plan()
        owners = [e for t in tags for e, _a in idx.tag_owner(t)]
        if cur is not None and cur[0] == "element" and any(o.id == cur[1] for o in owners):
            return Plan()
        site = 1
        return Plan("propose", proposal=_choice(idx, {"points": {"site": site}},
                                                f"the request names the tag {tags[0]}"))
    # 3. A template subject: each of them, one value across them, or ask.
    subs = subjects(idx, request)
    if not subs:
        if scope is None:
            return Plan("choose", choices=[_choice(idx, {"template": t.id}, f"{len(t.elements)} {t.name} element(s)")
                                           for t in idx.templates[:5] if t.elements]
                        + [_choice(idx, {"points": {"site": 1}}, "advanced: you name each tag")])
        return Plan()
    # R250: among subjects that fit the words equally, the one the calc is on is the subject —
    # "bearing temperature of each pump" on a calc for each Feed Pump stays there although
    # Centrifugal Pump fits the words as well (R240: nothing is proposed when the scope fits).
    if cur is not None and cur[0] in ("template", "element"):
        here = cur[1] if cur[0] == "template" else (idx.elements[cur[1]].template if cur[1] in idx.elements else None)
        parent_of = {s.template.id: idx.common_parent(s.template) for s in subs}
        for i, s in enumerate(subs):
            if s.score < subs[0].score:
                break
            p = parent_of.get(s.template.id)
            if s.template.id == here or (cur[0] == "element" and p is not None and p.id == cur[1]):
                subs.insert(0, subs.pop(i))
                break
    best = subs[0]
    if len(subs) > 1 and subs[1].score == best.score and not best.name_hit:
        # Two templates fit the words equally (e.g. a temperature on pumps and on tanks).
        if cur is not None and cur[0] == "template" and cur[1] in (best.template.id, subs[1].template.id):
            return Plan()
        return Plan("choose", choices=[_choice(idx, {"template": s.template.id}, _why_subject(idx, s, request))
                                       for s in subs[:2]])
    t = best.template
    parent = idx.common_parent(t)
    per = {"template": t.id}
    across = {"element": parent.id} if parent else None
    why = _why_subject(idx, best, request)
    how = intent(request, best)
    if how == "per":
        targets = [per]
    elif how == "across":
        targets = [across] if across else [per]
    elif how == "ambiguous":
        targets = ([across, per] if across else [per])
    else:                                            # plain: the element at hand fits, else each
        if cur is not None and cur[0] == "element":
            e = idx.elements.get(cur[1])
            if e is not None and e.template == t.id and all(a in e.attrs for a in best.attrs):
                return Plan()
            if e is not None and parent is not None and e.id == parent.id:
                return Plan()
        targets = [per] + ([across] if across else [])
        if scope is not None and _fits(idx, scope, targets):
            return Plan()
        return Plan("propose", proposal=_choice(idx, per, why))
    if scope is not None and _fits(idx, scope, targets):
        return Plan()
    if len(targets) == 1:
        tgt = targets[0]
        return Plan("propose", proposal=_choice(idx, tgt, why, t if "element" in tgt else None))
    return Plan("choose", choices=[_choice(idx, x, why, t if "element" in x else None) for x in targets])


# ── plant-wide sources for a need the current scope lacks (R242) ─────

def source_scope(needs: Sequence[Dict[str, Any]], request: str, scope: Optional[Dict[str, Any]],
                 idx: Optional[PlantIndex]) -> Optional[Dict[str, Any]]:
    """A scope proposal ({scope, label, why}) where every missing need has a source, or None."""
    if idx is None or not needs:
        return None
    text = request + " " + " ".join(str(n.get("quantity") or "") + " " + str(n.get("attribute") or "")
                                    for n in needs)
    subs = subjects(idx, text)
    if not subs:
        return None
    best = subs[0]
    t = best.template
    if not best.attrs:
        return None
    how = intent(request, best)
    parent = idx.common_parent(t)
    target = {"element": parent.id} if (how == "across" and parent) else {"template": t.id}
    if scope_key(target) == scope_key(scope):
        return None
    return _choice(idx, target, _why_subject(idx, best, request), t if "element" in target else None)


# For calc_authoring's relevance ranking of found tags (R251).
names_it = _names
attr_strength = _attr_strength

__all__ = ["fold_text", "names_it", "attr_strength", "PlantIndex", "build_index",
           "invalidate_index_cache", "index_cache_stats", "index_ttl_s", "INDEX_TTL_S", "asset_map_lines", "extra_points", "tag_asset", "plan_scope",
           "source_scope", "label_of", "scope_key", "Plan", "plant_refusal", "subjects", "intent",
           "named_elements", "named_tags", "MAX_INDEX_ELEMENTS", "MAX_ASSET_LINES", "MAX_ASSET_ENTRIES"]
