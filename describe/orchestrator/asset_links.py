"""
asset_links.py — peer relations between assets, which PremHist's asset model does not hold.

PremHist models containment and nothing else: an Element has a `parent`, and that is the only
edge in the graph. Every API path under `/api/v1/assets` reflects it — `?parent=`, `/path`,
`templates/{id}/elements`. There is no connections endpoint, and nothing in the catalog says that
Pump P-501 discharges into Tank T-2.

That absence is load-bearing for both Describe engines:

- **Displays.** `display_pipes` will route a pipe between any two symbols the request names. It
  has no way to know whether that pipe exists in the plant, so "connect the pump to the tank"
  draws the same line whether or not they are joined, and "draw what feeds Tank 2" cannot be
  answered at all — the engine does not know what feeds anything.
- **Calcs.** "total flow into T-2" needs the set of inlets. Containment cannot give it: the pumps
  that feed a tank are usually its siblings, not its children.

This module supplies that missing edge WITHOUT a server change, from two sources that already
exist on any PremHist install:

1. **Element attributes that name another element.** A site that models topology at all usually
   models it here: a "Discharges To" attribute on the Pump template whose static value is
   `/Plant/Area 1/Tank T-2`. PremHist stores and serves that today; nothing read it, because
   `calc_scope.Element` kept an attribute's `kind` and `units` and threw its value away. Keeping
   the value is what makes this source work (see `Element.attrs[...]["value"]`).

2. **A declared file.** `ORCH_ASSET_LINKS=<path>` (or `connections.json` beside the describe
   directory) for a plant whose topology is not in the asset model at all:

       {"links": [{"from": "/Plant/A1/Pump P-501", "to": "/Plant/A1/Tank T-2",
                   "rel": "feeds", "label": "process"}]}

   `rel` may be omitted (it defaults to `feeds`), and any word in `REL_WORDS` is accepted.

Both sources are merged and de-duplicated. Neither invents anything: a reference that does not
resolve to exactly one element is NOT dropped silently — it is kept in `unresolved` and reported,
because a topology that is configured and quietly ignored is the failure this package has been
finding all week.

Everything here is pure except `load_declared`, which reads one small JSON file and is called from
`build_index` through `asyncio.to_thread` like every other read.
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

# Bounds. A graph is grounding, not a dump: these keep a big plant's topology from crowding the
# prompt or the walk, and every cap is said out loud where it bites.
MAX_LINKS = 2000                # links held in one graph
MAX_WALK = 200                  # elements one upstream/downstream walk may visit
MAX_DEPTH = 6                   # hops one walk may take
MAX_PROMPT_LINES = 30           # CONNECTIONS lines shown to the model
MAX_DECLARED_BYTES = 1 << 20    # the declared file is read only this far
MAX_UNRESOLVED = 50             # broken references kept for reporting

LINKS_ENV = "ORCH_ASSET_LINKS"
DECLARED_NAME = "connections.json"

# ── the relation vocabulary ───────────────────────────────────────────
#
# Everything reduces to ONE directed relation, `feeds` (a --feeds--> b), plus a symmetric
# `connected to`. An attribute that names what is upstream of its owner is simply the same edge
# read backwards, so "Fed By" on B naming A becomes `A feeds B` — one canonical direction means a
# walk never has to ask which way an edge was written.
FEEDS = "feeds"
CONNECTED = "connected to"

# attribute-name words → (relation, reversed?). Matched as whole words against the attribute name.
REL_WORDS: Dict[str, Tuple[str, bool]] = {}
for _w in ("feeds", "feed", "supplies", "supply", "discharges", "discharge", "downstream",
           "outlet", "outlets", "drains", "drain", "vents", "vent", "sends", "send",
           "delivers", "deliver", "to", "destination", "dest", "sink", "next"):
    REL_WORDS[_w] = (FEEDS, False)
for _w in ("fed", "supplied", "upstream", "inlet", "inlets", "suction", "source", "sources",
           "from", "receives", "receive", "intake", "feedfrom", "previous", "prev"):
    REL_WORDS[_w] = (FEEDS, True)
for _w in ("connected", "connects", "connection", "connections", "linked", "links", "link",
           "tied", "ties", "joins", "joined", "peer", "peers", "adjacent", "neighbour",
           "neighbor", "neighbours", "neighbors"):
    REL_WORDS[_w] = (CONNECTED, False)

# A bare "to"/"from" is only a relation when the attribute name has another connective word in it
# ("Discharges To"). On its own, "To" is as likely to be a date range or a setpoint, and a wrong
# edge is worse than a missing one.
_WEAK = frozenset(("to", "from", "next", "previous", "prev", "source", "sources", "dest",
                   "destination", "sink"))

_WORD_RE = re.compile(r"[A-Za-z]+")
_REF_HINT_RE = re.compile(r"[/\\]|[A-Za-z]")
# A value that is written as a path is CLAIMING to name an asset, so failing to resolve it is a
# fault worth reporting. Anything else that happens not to match is simply a value.
_PATHLIKE_RE = re.compile(r"[/\\]")


def _words(s: Any) -> List[str]:
    return [w.casefold() for w in _WORD_RE.findall(str(s or ""))]


def relation_of(attr_name: Any) -> Optional[Tuple[str, bool]]:
    """`("feeds", reversed?)` when an attribute's NAME says it points at another asset, else None.

    "Discharges To" → (feeds, False); "Fed By" / "Upstream" → (feeds, True); "Connected To" →
    (connected to, False); "Setpoint" → None. A name made only of weak words ("To", "Source") is
    not enough on its own — see `_WEAK`."""
    ws = _words(attr_name)
    if not ws:
        return None
    hits = [(w, REL_WORDS[w]) for w in ws if w in REL_WORDS]
    if not hits:
        return None
    strong = [h for h in hits if h[0] not in _WEAK]
    if not strong:
        return None
    # A strong word decides the relation; a later "from"/"by" flips a forward one.
    rel, rev = strong[0][1]
    if rel == FEEDS and not rev:
        if "by" in ws or "from" in ws:
            rev = True
    return rel, rev


class Link:
    """One directed edge. `a feeds b`, or `a connected to b` (symmetric: stored once, walked
    both ways). `why` says where it came from, so a surprising edge can be traced to the
    attribute or the file line that produced it."""

    __slots__ = ("src", "dst", "rel", "label", "why")

    def __init__(self, src: int, dst: int, rel: str = FEEDS,
                 label: Optional[str] = None, why: str = "") -> None:
        self.src = int(src)
        self.dst = int(dst)
        self.rel = rel if rel in (FEEDS, CONNECTED) else FEEDS
        self.label = str(label) if label else None
        self.why = why

    @property
    def key(self) -> Tuple[int, int, str]:
        return (self.src, self.dst, self.rel)

    def __repr__(self) -> str:                                         # pragma: no cover - debug
        return f"<Link {self.src} {self.rel} {self.dst}>"


class Unresolved:
    """A reference that named something, and that something was not found — or was found more
    than once. Kept, never dropped: this is what gets reported so a mis-typed path is visible
    instead of silently producing no topology at all."""

    __slots__ = ("where", "attr", "value", "why")

    def __init__(self, where: str, attr: str, value: str, why: str) -> None:
        self.where = where
        self.attr = attr
        self.value = value
        self.why = why

    def line(self) -> str:
        return f"{self.where} | {self.attr} = {self.value!r}: {self.why}"


class LinkGraph:
    """The plant's peer relations, keyed by element id.

    Read-only once built, like `PlantIndex` — `build_index` shares one instance between concurrent
    requests, so nothing here mutates after `add`/`finish` have run."""

    def __init__(self) -> None:
        self.links: List[Link] = []
        self.unresolved: List[Unresolved] = []
        self.truncated = False
        self.sources: Set[str] = set()          # "attributes", "declared"
        self._out: Dict[int, List[Link]] = {}
        self._in: Dict[int, List[Link]] = {}
        self._seen: Set[Tuple[int, int, str]] = set()

    def __len__(self) -> int:
        return len(self.links)

    def __bool__(self) -> bool:
        return bool(self.links)

    def add(self, link: Link) -> bool:
        """Add one edge. A duplicate (same src, dst and relation) is dropped; a self-link is
        refused — an asset that feeds itself is a modelling mistake, not a topology."""
        if link.src == link.dst:
            return False
        if len(self.links) >= MAX_LINKS:
            self.truncated = True
            return False
        if link.key in self._seen:
            return False
        self._seen.add(link.key)
        self.links.append(link)
        self._out.setdefault(link.src, []).append(link)
        self._in.setdefault(link.dst, []).append(link)
        return True

    # ── reads ─────────────────────────────────────────────────────────
    def out(self, eid: Any) -> List[Link]:
        """Edges leaving `eid`: what it feeds, plus its symmetric connections."""
        try:
            i = int(eid)
        except (TypeError, ValueError):
            return []
        return list(self._out.get(i, ()))

    def into(self, eid: Any) -> List[Link]:
        """Edges arriving at `eid`: what feeds it, plus symmetric connections written the other
        way round."""
        try:
            i = int(eid)
        except (TypeError, ValueError):
            return []
        return list(self._in.get(i, ()))

    def touching(self, eid: Any) -> List[Link]:
        return self.out(eid) + self.into(eid)

    def feeders(self, eid: Any) -> List[int]:
        """The elements directly feeding `eid` (symmetric links are not inlets)."""
        return _dedupe_ints(l.src for l in self.into(eid) if l.rel == FEEDS)

    def fed(self, eid: Any) -> List[int]:
        """The elements `eid` directly feeds."""
        return _dedupe_ints(l.dst for l in self.out(eid) if l.rel == FEEDS)

    def peers(self, eid: Any) -> List[int]:
        """Symmetrically connected elements, either way round."""
        try:
            i = int(eid)
        except (TypeError, ValueError):
            return []
        return _dedupe_ints([l.dst for l in self.out(i) if l.rel == CONNECTED]
                            + [l.src for l in self.into(i) if l.rel == CONNECTED])

    def linked(self, a: Any, b: Any) -> Optional[Link]:
        """The edge joining `a` and `b` in either direction, or None. What a drafted pipe is
        checked against."""
        try:
            i, j = int(a), int(b)
        except (TypeError, ValueError):
            return None
        for l in self._out.get(i, ()):
            if l.dst == j:
                return l
        for l in self._out.get(j, ()):
            if l.dst == i:
                return l
        return None

    def _walk(self, start: Any, step: Any, depth: int) -> List[int]:
        try:
            i = int(start)
        except (TypeError, ValueError):
            return []
        depth = max(1, min(int(depth), MAX_DEPTH))
        seen: Set[int] = {i}            # cycle-safe: a recycle loop would otherwise never end
        out: List[int] = []
        frontier = [i]
        for _ in range(depth):
            nxt: List[int] = []
            for node in frontier:
                for other in step(node):
                    if other in seen or len(seen) >= MAX_WALK:
                        continue
                    seen.add(other)
                    out.append(other)
                    nxt.append(other)
            if not nxt:
                break
            frontier = nxt
        return out

    def upstream(self, eid: Any, depth: int = MAX_DEPTH) -> List[int]:
        """Everything that reaches `eid` by feeding, up to `depth` hops, nearest first."""
        return self._walk(eid, self.feeders, depth)

    def downstream(self, eid: Any, depth: int = MAX_DEPTH) -> List[int]:
        """Everything `eid` reaches by feeding, up to `depth` hops, nearest first."""
        return self._walk(eid, self.fed, depth)


def _dedupe_ints(xs: Iterable[int]) -> List[int]:
    out: List[int] = []
    seen: Set[int] = set()
    for x in xs:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


# ── resolving a reference to an element ───────────────────────────────

def _key(s: Any) -> str:
    """The comparison form of a path or a name.

    Normalised to NFC first. "Pómpa" can be stored as one character or as `o` plus a combining
    accent; the two look identical, compare unequal, and are both produced in the wild - a path
    copied off a Mac is usually decomposed, the same path typed on Windows is composed. Without
    this, an element and a reference to it that LOOK the same resolve to nothing, and the site is
    told its topology has a broken path it cannot see anything wrong with."""
    try:
        s = unicodedata.normalize("NFC", str(s or ""))
    except (TypeError, ValueError):                  # pragma: no cover - defensive
        s = str(s or "")
    return " ".join(s.strip().strip("/").casefold().split())


class _Resolver:
    """Element references → ids, the way a person reads them: an exact path, else a unique name,
    else a unique path tail. Ambiguity is never guessed — two pumps called "P-501" in different
    areas give `ambiguous`, which is reported rather than resolved to the first one."""

    def __init__(self, elements: Dict[int, Any]) -> None:
        self.by_path: Dict[str, List[int]] = {}
        self.by_name: Dict[str, List[int]] = {}
        self.by_tail: Dict[str, List[int]] = {}
        for eid, e in (elements or {}).items():
            try:
                i = int(eid)
            except (TypeError, ValueError):
                continue
            p = _key(getattr(e, "path", "") or "")
            n = _key(getattr(e, "name", "") or "")
            if p:
                self.by_path.setdefault(p, []).append(i)
                self.by_tail.setdefault(p.rsplit("/", 1)[-1], []).append(i)
            if n:
                self.by_name.setdefault(n, []).append(i)

    def resolve(self, ref: Any) -> Tuple[Optional[int], str]:
        """`(element id, "")`, or `(None, why)`."""
        k = _key(ref)
        if not k:
            return None, "empty reference"
        if not _REF_HINT_RE.search(k):
            return None, "not a name or a path"
        for table, what in ((self.by_path, "path"), (self.by_name, "name"), (self.by_tail, "name")):
            hits = table.get(k)
            if not hits:
                continue
            if len(hits) == 1:
                return hits[0], ""
            return None, f"{len(hits)} elements share this {what} — write the full path"
        return None, "no element has this path or name"


# ── source 1: element attributes ──────────────────────────────────────

def from_attributes(elements: Dict[int, Any]) -> Tuple[List[Link], List[Unresolved]]:
    """Links an attribute's own name and value declare, for every element in the index.

    Only an attribute whose NAME reads as a relation is considered (`relation_of`), and only its
    static value is followed — a tag-bound attribute holds a measurement, never a reference. A
    value naming several assets ("T-2, T-3" or "A; B") becomes several links, which is how a
    header with two outlets is actually written.

    **The value does the real filtering, not the name.** The name vocabulary is deliberately
    generous, so "Discharge Pressure" and "Feed Rate" are both considered — and both rejected,
    because an attribute carrying units is a measurement, and a value that neither looks like a
    path nor names an element is just a value. Only a path-shaped value that resolves to nothing,
    or a reference that names several assets, is reported: those are the typo and the genuine
    ambiguity, and burying them under every "Feed Rate = high" in the plant would hide them."""
    res = _Resolver(elements)
    links: List[Link] = []
    bad: List[Unresolved] = []
    for eid, e in sorted((elements or {}).items(), key=lambda kv: _as_int(kv[0])):
        attrs = getattr(e, "attrs", None)
        if not isinstance(attrs, dict):
            continue
        where = getattr(e, "path", "") or getattr(e, "name", "") or f"#{eid}"
        for an, a in sorted(attrs.items()):
            if not isinstance(a, dict) or a.get("tag") or a.get("units"):
                continue
            rel = relation_of(an)
            if rel is None:
                continue
            for ref in _split_refs(a.get("value")):
                target, why = res.resolve(ref)
                if target is None:
                    if (_PATHLIKE_RE.search(ref) or "share this" in why) \
                            and len(bad) < MAX_UNRESOLVED:
                        bad.append(Unresolved(str(where), str(an), str(ref), why))
                    continue
                kind, reverse = rel
                src, dst = (target, int(eid)) if reverse else (int(eid), target)
                links.append(Link(src, dst, kind, label=None, why=f"{where} | {an}"))
    return links, bad


def _as_int(x: Any) -> int:
    try:
        return int(x)
    except (TypeError, ValueError):
        return 0


_SPLIT_RE = re.compile(r"[,;\n]+|\s+\band\b\s+", re.I)


def _split_refs(raw: Any) -> List[str]:
    """One attribute value → the references it names. A non-string value (a number, a bool, a
    dict) names nothing: a reference is text."""
    if isinstance(raw, dict):
        raw = raw.get("value") if isinstance(raw.get("value"), str) else None
    if not isinstance(raw, str):
        return []
    out = [p.strip() for p in _SPLIT_RE.split(raw)]
    return [p for p in out if p]


# ── source 2: the declared file ───────────────────────────────────────

def declared_path(describe_dir: Optional[str] = None) -> Optional[str]:
    """Where a declared topology would be: `ORCH_ASSET_LINKS` if set, else `connections.json`
    beside the describe directory. None when neither exists.

    A path given in the environment is returned WHETHER OR NOT it exists, so `load_declared`
    reports that it could not be read. Setting the variable is a statement that a topology is
    meant to be loaded; answering a typo in it with silence is how a feature ends up configured
    and never called."""
    env = (os.environ.get(LINKS_ENV) or "").strip()
    if env:
        return env
    if describe_dir:
        p = os.path.join(describe_dir, DECLARED_NAME)
        if os.path.isfile(p):
            return p
    return None


def load_declared(path: Optional[str]) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """`(rows, error)` from the declared file. The ONLY I/O in this module.

    An unreadable or malformed file is an error that is reported, never an exception and never a
    silent empty topology — a file the operator wrote and the engine ignored is the bug this
    whole module exists to avoid."""
    if not path:
        return [], None
    try:
        if os.path.getsize(path) > MAX_DECLARED_BYTES:
            return [], f"{path} is larger than {MAX_DECLARED_BYTES} bytes"
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, UnicodeDecodeError) as e:
        return [], f"{path} could not be read: {e}"
    rows = data.get("links") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return [], f"{path} has no \"links\" list"
    return [r for r in rows if isinstance(r, dict)], None


def from_declared(rows: Sequence[Dict[str, Any]],
                  elements: Dict[int, Any]) -> Tuple[List[Link], List[Unresolved]]:
    """Declared rows → links, with every unresolved end reported."""
    res = _Resolver(elements)
    links: List[Link] = []
    bad: List[Unresolved] = []
    for i, r in enumerate(rows or []):
        a_ref, b_ref = r.get("from"), r.get("to")
        rel_raw = r.get("rel") or r.get("relation") or FEEDS
        rel, reverse = (relation_of(rel_raw) or (FEEDS, False))
        where = f"{DECLARED_NAME} #{i + 1}"
        a, why_a = res.resolve(a_ref)
        b, why_b = res.resolve(b_ref)
        if a is None:
            bad.append(Unresolved(where, "from", str(a_ref), why_a))
        if b is None:
            bad.append(Unresolved(where, "to", str(b_ref), why_b))
        if a is None or b is None:
            continue
        src, dst = (b, a) if reverse else (a, b)
        links.append(Link(src, dst, rel, label=r.get("label"), why=where))
    return links, bad


# ── building the graph ────────────────────────────────────────────────

def build(elements: Dict[int, Any], declared_rows: Sequence[Dict[str, Any]] = (),
          declared_error: Optional[str] = None) -> LinkGraph:
    """The whole topology: attributes first, then the declared file. Both sources are additive and
    de-duplicated, so declaring an edge the attributes already imply changes nothing."""
    g = LinkGraph()
    a_links, a_bad = from_attributes(elements)
    for l in a_links:
        if g.add(l):
            g.sources.add("attributes")
    d_links, d_bad = from_declared(declared_rows, elements)
    for l in d_links:
        if g.add(l):
            g.sources.add("declared")
    g.unresolved = a_bad + d_bad
    if declared_error:
        g.unresolved.append(Unresolved(DECLARED_NAME, "file", "", declared_error))
    return g


# ── the prompt block ──────────────────────────────────────────────────

def _label(elements: Dict[int, Any], eid: int) -> str:
    e = (elements or {}).get(eid)
    return str(getattr(e, "path", None) or getattr(e, "name", None) or f"#{eid}")


PROMPT_LINES_ENV = "ORCH_CONNECTION_LINES"


def prompt_lines_cap() -> int:
    """How many connections the prompt lists; env `ORCH_CONNECTION_LINES`."""
    try:
        raw = (os.environ.get(PROMPT_LINES_ENV) or "").strip()
        return max(1, min(500, int(float(raw)))) if raw else MAX_PROMPT_LINES
    except (TypeError, ValueError):
        return MAX_PROMPT_LINES


def lines(graph: Optional[LinkGraph], elements: Dict[int, Any],
          focus: Optional[Iterable[Any]] = None,
          max_lines: Optional[int] = None) -> List[str]:
    """The CONNECTIONS block: one line per edge, paths as written.

    `focus` narrows it to the edges touching those elements (the ones a request is about), with
    the rest counted rather than listed. The cap is always said out loud — a truncated topology
    that looked complete would let the model conclude that two assets are NOT connected, which is
    exactly the kind of false absence R239 was written about."""
    if max_lines is None:
        max_lines = prompt_lines_cap()
    if not graph or not graph.links:
        return []
    want: Optional[Set[int]] = None
    if focus is not None:
        # A focus that resolves to nothing means NOTHING, not everything. Widening it back to the
        # whole plant would put another area's topology in front of a model reasoning about this
        # one - a quiet way to make a grounded prompt wrong. `None` is how a caller asks for all
        # of it; `calc_authoring` passes `focus or None` for exactly that reason.
        want = set()
        for f in focus:
            try:
                want.add(int(f))
            except (TypeError, ValueError):
                continue
    chosen = [l for l in graph.links if want is None or l.src in want or l.dst in want]
    if not chosen:
        return []
    shown = chosen[:max(1, int(max_lines))]
    out = [f"CONNECTIONS ({len(chosen)} between these assets; the asset model holds containment "
           f"only, so this is the only record of what joins what):"]
    for l in shown:
        arrow = "->" if l.rel == FEEDS else "<->"
        tail = f"  [{l.label}]" if l.label else ""
        out.append(f"- {_label(elements, l.src)} {arrow} {_label(elements, l.dst)}{tail}")
    if len(chosen) > len(shown):
        out.append(f"- … and {len(chosen) - len(shown)} more connections (not shown) — do NOT read "
                   "this list as complete")
    return out


# ── reading a direction out of the request ────────────────────────────
#
# The walks above (`upstream`, `downstream`, `feeders`, `fed`, `peers`) were built in r21 and had
# no callers: the graph could say whether two assets are joined, and nothing could ask it what
# feeds a tank. These two functions are what connect a request's words to them.

MAX_FOCUS = 24                  # elements one expansion may add to a prompt's focus
FOCUS_DEPTH = 2                 # hops followed from a named asset

UP = "up"                       # what feeds the named asset
DOWN = "down"                   # what the named asset feeds

# Matched against the whole request, lower-cased. Deliberately conservative: a word that could
# mean either direction is treated as BOTH rather than guessed at, because showing one hop too
# many costs a prompt line and showing the wrong direction answers a different question.
_UP_RE = re.compile(r"\bupstream\b|\binlets?\b|\bfeeding\b|\bsuppl(?:y|ies|ying)\b"
                    r"|\bflow(?:s|ing)?\s+into\b|\b(?:what|which|everything|all|anything)\s+"
                    r"(?:\w+\s+){0,2}feeds?\b|\binto\s+the\b|\bsource of\b", re.I)
_DOWN_RE = re.compile(r"\bdownstream\b|\boutlets?\b|\bout\s+of\b", re.I)
# A relation verb with an object ("the pumps that discharge to T-2") does not say which end the
# request is ABOUT: name the pump and the tank is downstream, name the tank and the pumps are
# upstream. Both, rather than a guess - one extra prompt line against answering the wrong
# question. The unambiguous words above keep their single direction.
_BOTH_RE = re.compile(r"\bfeed\s+system\b|\bconnect(?:ed|ions?)\b|\btopolog(?:y|ies)\b"
                      r"|\bnetwork\b"
                      r"|\bdischarges?\s+(?:to|into)\b|\bfeeds?\s+(?:into|to)\b|\bsends?\s+to\b", re.I)
# Deliberately NOT here: header, train, circuit, loop. Those name equipment, not a question about
# connectivity - "the header pressure" would have widened the focus on every plant that has one,
# and "the inlets of the header" would have come back as both directions when it plainly asks for
# one. A word earns a place above only by indicating that the REQUEST is about what joins what.


def direction_of(request: Any) -> Set[str]:
    """`{"up"}`, `{"down"}`, both, or an empty set when the request asks nothing about topology.

    An empty set is the common case and must stay cheap: a request that does not ask what joins
    what pays nothing for this."""
    text = str(request or "")
    if not text.strip():
        return set()
    want: Set[str] = set()
    if _UP_RE.search(text):
        want.add(UP)
    if _DOWN_RE.search(text):
        want.add(DOWN)
    if _BOTH_RE.search(text):
        want.update((UP, DOWN))
    return want


def expand_focus(graph: Optional[LinkGraph], seeds: Iterable[Any], request: Any = "",
                 *, depth: int = FOCUS_DEPTH, cap: int = MAX_FOCUS) -> List[int]:
    """`seeds` plus the assets the request's direction reaches from them, nearest first.

    The seeds always come back, in order, even when the graph is empty or the request asks nothing
    about topology — so a caller can use this unconditionally in place of its own focus list."""
    out: List[int] = []
    seen: Set[int] = set()
    for s in seeds or ():
        try:
            i = int(s)
        except (TypeError, ValueError):
            continue
        if i not in seen:
            seen.add(i)
            out.append(i)
    want = direction_of(request)
    if not graph or not want or not out:
        return out
    added = 0
    for i in list(out):
        for d in (UP, DOWN):
            if d not in want:
                continue
            walk = graph.upstream(i, depth) if d == UP else graph.downstream(i, depth)
            for other in walk:
                if other in seen or added >= cap:
                    continue
                seen.add(other)
                out.append(other)
                added += 1
    return out


def summary(graph: Optional[LinkGraph]) -> Dict[str, Any]:
    """What /health and the selftest report: how many edges, from where, and how many references
    did not resolve."""
    if graph is None:
        return {"links": 0, "sources": [], "unresolved": 0, "truncated": False}
    return {"links": len(graph.links), "sources": sorted(graph.sources),
            "unresolved": len(graph.unresolved), "truncated": graph.truncated,
            "examples": [u.line() for u in graph.unresolved[:5]]}


__all__ = ["Link", "LinkGraph", "Unresolved", "build", "lines", "summary", "relation_of",
           "from_attributes", "from_declared", "load_declared", "declared_path",
           "direction_of", "expand_focus", "UP", "DOWN",
           "FEEDS", "CONNECTED", "LINKS_ENV", "DECLARED_NAME",
           "MAX_LINKS", "MAX_WALK", "MAX_DEPTH", "MAX_PROMPT_LINES", "MAX_FOCUS", "FOCUS_DEPTH"]
