"""
calc_evidence.py — what the DATA says about a drafted calc, after the document has been judged.

`POST /api/v1/calcs/validate` is the only judge a draft has ever had, and it is a judge of the
DOCUMENT: the functions exist, the units compose, the windows fit inside `max_lookback`. It is
deterministic, it is right, and it cannot see a single stored sample. So a calc can pass it
cleanly and still be useless in three ways nobody finds until it has been running for a week:

- **It duplicates one that already exists.** The person drafting does not know the plant's 180
  calcs by heart, and neither does the model: the grounding lists assets and tags, never calcs.
  Two alarms on the same tag with slightly different thresholds is the commonest way a plant's
  calc list rots.
- **Its threshold is in the wrong place.** Valid, well-formed, and either never true or always
  true. `validate` has no opinion, because the question is about history, not syntax.
- **It targets equipment that has produced nothing.** A new alarm on an asset whose frames stop
  three months ago is usually a tag that died, not an asset that behaved.

This module answers those from PremHist's own history, through reads the client already had and
nothing called:

- `frames()` — shipped on `PremhistRest` from the start, referenced in API.md §11, and never
  invoked by any caller in the package. It is the record of what actually happened.
- `calcs()` — the calc list, for the duplicate check.
- `dry_run_calc()` — the draft itself run over stored history. OFF unless `ORCH_CALC_DRY_RUN` is
  set, because it is the one call in this client that is not read-only (PremHist keeps the dry
  run's id so `approve` can quote it).

**Evidence never blocks a draft and never edits the document.** It produces notes beside an
answer that has already been judged. A calc the data finds doubtful may still be exactly what the
person wants — a new asset has no history, and an alarm nobody wants to fire is a good alarm. So
every finding is phrased as what was observed, the person decides, and a failed read costs a note
rather than the draft. Everything is bounded: at most `MAX_CALLS` round trips inside
`budget_s` seconds, after which whatever was gathered is returned as it stands.
"""

from __future__ import annotations

import asyncio
import inspect
import os
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

ENABLED_ENV = "ORCH_CALC_EVIDENCE"          # "0"/"off"/"false"/"no" turns the whole pass off
try:
    # The client's POST allowlist is the authority: with this unset it REFUSES the dry run, so
    # the two must never drift apart. Imported rather than repeated; the literal is the fallback
    # for a `ground` that is not a PremhistRest at all.
    from .premhist_rest import DRY_RUN_ENV
except Exception:                                            # pragma: no cover - standalone use
    DRY_RUN_ENV = "ORCH_CALC_DRY_RUN"
WINDOW_ENV = "ORCH_CALC_EVIDENCE_WINDOW"    # how far back history is read (default -7d)
BUDGET_ENV = "ORCH_CALC_EVIDENCE_BUDGET_S"

DEFAULT_WINDOW = "-7d"
DEFAULT_BUDGET_S = 6.0
DRY_RUN_WINDOW = "-15m"      # what seed_examples uses before approving; short enough to be cheap
MAX_CALLS = 7                # round trips this whole pass may make
MAX_ELEMENTS = 3             # scope instances whose history is read
MAX_DUPLICATES = 5           # duplicates named in the evidence
MAX_FRAMES = 500             # frames asked for per read (a count, not a listing)


def _on(name: str, default: bool) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "off", "false", "no")


def enabled() -> bool:
    """The GET-only checks. On by default: two or three cheap reads beside a draft that has
    already cost a model call."""
    return _on(ENABLED_ENV, True)


def dry_run_enabled() -> bool:
    """The POST. Off by default — see the module docstring."""
    return _on(DRY_RUN_ENV, False)


def window() -> str:
    return (os.environ.get(WINDOW_ENV) or "").strip() or DEFAULT_WINDOW


def budget_s() -> float:
    try:
        v = float((os.environ.get(BUDGET_ENV) or "").strip())
        return v if v > 0 else DEFAULT_BUDGET_S
    except ValueError:
        return DEFAULT_BUDGET_S


async def _g(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Every read offloaded, exactly as `calc_scope._g` does: `PremhistRest` is synchronous
    urllib, and calling it on the event loop would stall every other request for the round trip."""
    res = await asyncio.to_thread(fn, *args, **kwargs)
    if inspect.isawaitable(res):
        res = await res
    return res


def _key(s: Any) -> str:
    return " ".join(str(s or "").strip().casefold().split())


def _outputs_of(document: Any) -> List[str]:
    """The names a calc writes. `outputs` is a list of names, or of objects carrying one."""
    out: List[str] = []
    for o in (document or {}).get("outputs") or [] if isinstance(document, dict) else []:
        if isinstance(o, str) and o.strip():
            out.append(o.strip())
        elif isinstance(o, dict):
            for k in ("name", "tag", "attribute"):
                if isinstance(o.get(k), str) and o[k].strip():
                    out.append(o[k].strip())
                    break
    return out


def _scope_elements(scope: Any, index: Any) -> List[int]:
    """The element ids a scope runs on — one for an element scope, the template's instances for a
    template scope, nothing for a tags scope (a tag is not an asset)."""
    if not isinstance(scope, dict):
        return []
    if isinstance(scope.get("element"), int):
        return [int(scope["element"])]
    tid = scope.get("template")
    if isinstance(tid, int) and index is not None:
        try:
            t = index.template(tid)
            if t is not None:
                return [int(i) for i in (getattr(t, "elements", None) or [])][:MAX_ELEMENTS]
        except Exception:
            return []
    return []


class _Budget:
    """A wall clock and a call count. Both are hard: evidence is a courtesy beside a finished
    draft, and it is never worth making the person wait for it."""

    def __init__(self, seconds: float, calls: int = MAX_CALLS) -> None:
        self.t0 = time.monotonic()
        self.seconds = seconds
        self.left = calls
        self.spent = False

    def take(self) -> bool:
        if self.left <= 0 or (time.monotonic() - self.t0) >= self.seconds:
            self.spent = True
            return False
        self.left -= 1
        return True


# ── the checks ────────────────────────────────────────────────────────

def find_duplicates(existing: Sequence[Dict[str, Any]], *, name: Any, outputs: Sequence[str],
                    scope: Any, self_id: Optional[int] = None,
                    kind: str = "calc") -> List[Dict[str, Any]]:
    """Calcs already on this historian that look like the drafted one.

    Two rules, both conservative, because a false "this already exists" is worse than a missed
    one — it argues against a calc the person has good reason to want:

    - the same NAME, which PremHist would reject on save anyway, so saying it now saves a round;
    - the same OUTPUT name on the same scope, which is the real duplicate: two calcs writing one
      attribute, last writer wins, and nothing in the document says so.

    A listed entry missing the field a rule needs is skipped, never guessed at. `self_id` is the
    id of the thing being EDITED, which is never its own duplicate - a blank display that
    already exists and is now being described into would otherwise report itself."""
    want_name = _key(name)
    # folded for comparison, original kept for the note: a duplicate reported as "already writes
    # 'bearing alarm'" names something the person cannot find, because that is not how it is spelt.
    want_out = {_key(o): str(o) for o in outputs if _key(o)}
    want_scope = _scope_key(scope)
    hits: List[Dict[str, Any]] = []
    for c in existing or []:
        if not isinstance(c, dict):
            continue
        cid = c.get("id")
        if self_id is not None and isinstance(cid, int) and int(cid) == int(self_id):
            continue
        why = None
        if want_name and _key(c.get("name")) == want_name:
            why = f"a {kind} of this name already exists"
        elif want_out:
            theirs = {_key(o) for o in _outputs_of(c.get("document") if isinstance(c.get("document"), dict) else c)}
            shared = sorted(set(want_out) & theirs)
            if shared and (want_scope is None or _scope_key(c.get("scope")) in (None, want_scope)):
                why = ("already writes " + ", ".join(f"'{want_out[s]}'" for s in shared[:3]))
        if why:
            hits.append({"id": cid, "name": c.get("name"), "why": why})
            if len(hits) >= MAX_DUPLICATES:
                break
    return hits


def _scope_key(scope: Any) -> Optional[Tuple[str, Any]]:
    if not isinstance(scope, dict):
        return None
    for k in ("element", "template"):
        if scope.get(k) is not None:
            return (k, scope[k])
    return None


# The dry run's reply is documented as `{dry_run_id, hash, problems, ...}`; what the rest holds
# is not written down, and a field name invented here would be a lie that reads like a check.
# So: look for a count under the names a count would plausibly have, accept only a real integer,
# and return None - "cannot tell" - rather than 0 when none is there. None and 0 are reported
# differently on purpose, because "it produced nothing" and "nobody said" are different facts.
_COUNT_KEYS = ("rows", "values", "points", "samples", "count", "n", "produced", "written")


def _note(rule: str, text: str) -> Any:
    """Tag an evidence note with the rule behind it.

    The guards were tagged in r36 and these were not, so a draft could show the person a note
    while the guard report counted none: "0 of 2 requests drew a note" under an answer that drew
    one. A statistic that disagrees with what the person was shown is worse than no statistic."""
    try:
        from . import calc_scope as _cs
        return _cs.note(rule, text)
    except Exception:                                # noqa: BLE001
        return text


def _frame_writers(calcs: Optional[List[Dict[str, Any]]]) -> Optional[int]:
    """How many calcs on this plant WRITE frames, or None when the list was never read.

    None and 0 are different answers and are reported differently: "nobody writes frames here"
    is the plant's shape, while "we could not tell" is an absence of knowledge."""
    if calcs is None:
        return None
    n = 0
    for c in calcs:
        if isinstance(c, dict) and str(c.get("kind") or "").strip().lower() == "frame":
            n += 1
    return n


def _produced_count(reply: Any) -> Optional[int]:
    if not isinstance(reply, dict):
        return None
    for k in _COUNT_KEYS:
        v = reply.get(k)
        if isinstance(v, bool):
            continue
        if isinstance(v, int):
            return v
        if isinstance(v, list):
            return len(v)
    for k in ("result", "output", "outputs", "series"):
        v = reply.get(k)
        if isinstance(v, list):
            return len(v)
        if isinstance(v, dict):
            inner = _produced_count(v)
            if inner is not None:
                return inner
    return None

def _count_frames(rows: Any) -> Tuple[int, int]:
    """(frames, still open). A frame with no end is open — the field is named `to` or `end`
    depending on the build, so both are accepted and neither is required."""
    n = open_n = 0
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        n += 1
        if r.get("open") is True:
            open_n += 1
        elif r.get("open") is None and r.get("to") is None and r.get("end") is None:
            open_n += 1
    return n, open_n


# ── the pass ──────────────────────────────────────────────────────────

async def gather(ground: Any, *, document: Dict[str, Any], scope: Any = None,
                 calc_id: Optional[int] = None, index: Any = None) -> Dict[str, Any]:
    """Evidence about a draft that has already validated. Never raises.

    Returns `{checked, window, duplicates, history, dry_run, notes, seconds}`. `notes` is the only
    part the person sees by default — `draft_calc` appends it to the draft's own notes."""
    ev: Dict[str, Any] = {"checked": [], "window": window(), "duplicates": [], "history": {},
                          "dry_run": None, "notes": [], "seconds": 0.0}
    if not enabled():
        return ev
    b = _Budget(budget_s())
    notes: List[str] = ev["notes"]
    # Kept from the duplicate check below so the history check can say WHY a historian holds no
    # frames. Empty also means "the list was never read", which is why `_frame_writers` answers
    # None rather than 0 for that case.
    known_calcs: Optional[List[Dict[str, Any]]] = None

    # 1. Duplicates — one GET, and the highest-value check of the three.
    listf = getattr(ground, "calcs", None)
    if callable(listf) and b.take():
        try:
            existing = list(await _g(listf, 1000) or [])
            known_calcs = existing
            # An archived calc with the same name still collides, the way an archived DISPLAY
            # demonstrably does (`seed_examples` queries that endpoint twice for this reason).
            # Whether /api/v1/calcs honours the flag is not something this package can show, so
            # it is asked for and a refusal is tolerated: with support, the blind spot closes;
            # without it, the call either repeats the first answer (de-duplicated below) or
            # fails and the check carries on with what it has.
            if b.take():
                try:
                    more = await _g(listf, 1000, archived=True)
                    have = {id(c) for c in existing}
                    keys = {_key(c.get("name")) for c in existing if isinstance(c, dict)}
                    for c in more or []:
                        if isinstance(c, dict) and _key(c.get("name")) not in keys:
                            existing.append(c)
                            keys.add(_key(c.get("name")))
                except Exception:
                    pass
            ev["checked"].append("duplicates")
            dups = find_duplicates(existing, name=(document or {}).get("name"),
                                   outputs=_outputs_of(document), scope=scope, self_id=calc_id)
            ev["duplicates"] = dups
            for d in dups[:3]:
                nm = d.get("name") or f"calc {d.get('id')}"
                notes.append(_note("evidence.duplicate",
                                   f"'{nm}' {d.get('why')} — check this is not a second copy "
                                   f"of it"))
        except Exception as e:
            notes.append(f"could not check for an existing calc like this one: {_why(e)}")

    # 2. History — what the plant and this calc have actually produced. `frames()` has been on the
    #    client since the first release and no caller had ever used it.
    framef = getattr(ground, "frames", None)
    if callable(framef):
        hist: Dict[str, Any] = {}
        w = window()
        # Does this historian hold ANY frames in the window? One read, and it is what makes every
        # zero below mean something. Without it, "no frames on this asset" fires on every draft on
        # an install that stores no frames at all - a true sentence that implies a fault, which is
        # the false-absence trap R239 was written about, pointed at history instead of assets.
        plant_frames: Optional[int] = None
        reachable = True
        if b.take():
            try:
                plant_frames, _ = _count_frames(await _g(framef, w, "now", limit=1))
                hist["plant_any"] = bool(plant_frames)
                ev["checked"].append("history")
                if not plant_frames:
                    # WHY there are none matters. A frame is written by a frame calc; a plant
                    # with none will never hold one, and saying only "this historian has
                    # recorded no frames" reads as a historian that is not recording - it read
                    # that way to me, and I repeated it to the person as a fault. On a plant
                    # that has no frame calc at all, the honest sentence is the other one.
                    writers = _frame_writers(known_calcs)
                    # RECORDED, not only said. The two branches below mean opposite things - one
                    # is the plant's shape and one is a historian that has stopped - and the
                    # difference lived only in the prose of a note. The report therefore read
                    # both as "this historian recorded none in the window", which is the
                    # alarming one, and so reintroduced one layer up the exact false-absence
                    # trap these two branches exist to avoid. None, 0 and N are three answers.
                    hist["frame_writers"] = writers
                    if writers == 0:
                        notes.append(_note(
                            "evidence.no_history",
                            "no calc on this plant writes frames, so there is no history to "
                            "check this draft against - that is the plant's shape, not a "
                            "historian that has stopped recording"))
                    else:
                        notes.append(_note(
                            "evidence.no_history",
                            f"this historian has recorded no frames at all since {w}"
                            + (f", though {writers} calc(s) write them" if writers else "")
                            + ", so there is no history to check this draft against"))
            except Exception as e:
                # If the frames endpoint cannot be read at all, the per-calc and per-element reads
                # would fail the same way: three notes saying one thing, and two round trips spent
                # proving it. Say it once and stop.
                reachable = False
                notes.append(f"could not read this plant's history: {_why(e)}")
        # A zero is only worth saying when frames exist somewhere to be missing from.
        zeros_mean_something = bool(plant_frames)
        if reachable and calc_id is not None and b.take():
            try:
                rows = await _g(framef, w, "now", calc=int(calc_id), limit=MAX_FRAMES)
                n, open_n = _count_frames(rows)
                hist["calc"] = {"frames": n, "open": open_n}
                if "history" not in ev["checked"]:
                    ev["checked"].append("history")
                if n == 0:
                    if zeros_mean_something:
                        notes.append(f"this calc has produced no frames since {w}, on a historian "
                                     "that has recorded others — check it is firing at all")
                else:
                    notes.append(f"this calc produced {n} frame{'' if n == 1 else 's'} since {w}"
                                 + (f", {open_n} still open" if open_n else "")
                                 + " — the change will apply to what it does next, not to those")
            except Exception as e:
                notes.append(f"could not read this calc's history: {_why(e)}")
        eids = _scope_elements(scope, index) if reachable else []
        seen = 0
        per: List[Dict[str, Any]] = []
        for eid in eids[:MAX_ELEMENTS]:
            if not b.take():
                break
            try:
                rows = await _g(framef, w, "now", element=int(eid), limit=MAX_FRAMES)
                n, open_n = _count_frames(rows)
                per.append({"element": int(eid), "frames": n, "open": open_n})
                seen += n
            except Exception as e:
                notes.append(f"could not read the history of element {eid}: {_why(e)}")
                break
        if per:
            hist["elements"] = per
            if "history" not in ev["checked"]:
                ev["checked"].append("history")
            if seen == 0:
                if zeros_mean_something:
                    notes.append(_note("evidence.quiet_asset",
                                       f"no frames on "
                                       f"{'this asset' if len(per) == 1 else 'these assets'} "
                                       f"since {w} — nothing has been raised about "
                                       f"{'it' if len(per) == 1 else 'them'} in that time"))
            else:
                notes.append(f"{seen} frame{'' if seen == 1 else 's'} already recorded on "
                             f"{'this asset' if len(per) == 1 else 'these assets'} since {w} — "
                             "something may already be watching this")
        ev["history"] = hist

    # 3. The dry run: the draft itself over stored history. Opt-in, because it is a POST.
    dryf = getattr(ground, "dry_run_calc", None)
    if dry_run_enabled() and callable(dryf) and b.take():
        ev["checked"].append("dry_run")
        try:
            got = await _g(dryf, document, calc=calc_id, from_=DRY_RUN_WINDOW, to="now")
            got = got if isinstance(got, dict) else {}
            probs = [p for p in got.get("problems") or [] if isinstance(p, dict)]
            errs = [p for p in probs if p.get("severity") == "error"]
            ev["dry_run"] = {"ran": bool(got.get("dry_run_id")), "window": DRY_RUN_WINDOW,
                             "id": got.get("dry_run_id"), "problems": probs[:5]}
            if not got.get("dry_run_id"):
                notes.append(f"the dry run over {DRY_RUN_WINDOW} produced no run id"
                             + (f": {_problem(errs[0])}" if errs else ""))
            elif errs:
                notes.append(f"the dry run over {DRY_RUN_WINDOW} reported: {_problem(errs[0])}")
            else:
                # "No problems" is not "it produced something". A calc whose every input stopped
                # updating runs perfectly and returns nothing, and saying only that it was clean
                # is the silent wrong answer this package exists to catch: the person approves a
                # calc that can never fire. API.md documents the reply as
                # `{dry_run_id, hash, problems, ...}` and does not say what the rest is, so this
                # reads a count only where the reply actually carries one and claims nothing
                # about production where it does not.
                produced = _produced_count(got)
                ev["dry_run"]["produced"] = produced
                if produced == 0:
                    notes.append(_note("data.idle",
                                       f"the dry run over {DRY_RUN_WINDOW} ran cleanly and "
                                       f"produced NOTHING - every input may have stopped "
                                       f"updating, and a calc over idle data is clean and "
                                       f"useless"))
                elif produced is None:
                    notes.append(f"dry run over {DRY_RUN_WINDOW}: no problems (the reply does "
                                 f"not say how much it produced, so this is not evidence that "
                                 f"it produced anything)")
                else:
                    notes.append(f"dry run over {DRY_RUN_WINDOW}: no problems, {produced} "
                                 f"value(s) produced")
        except Exception as e:
            ev["dry_run"] = {"ran": False, "why": _why(e)}
            notes.append(f"could not dry-run the draft: {_why(e)}")
    elif not dry_run_enabled():
        ev["dry_run"] = {"ran": False, "why": f"off — set {DRY_RUN_ENV}=1 to run the draft over "
                                              "stored history before approving"}

    if b.spent:
        notes.append("the history check stopped at its budget; what it did read is above")
    ev["seconds"] = round(time.monotonic() - b.t0, 3)
    return ev


async def gather_display(ground: Any, *, name: Any,
                         display_id: Optional[int] = None) -> Dict[str, Any]:
    """Evidence about a drafted DISPLAY. Never raises.

    Much smaller than the calc pass, because only one of its three checks transfers: a display has
    no stored frames of its own and nothing to dry-run. What it does have is the same name
    collision, and `GET /api/v1/displays` supports `archived` for certain - so this asks twice,
    the way `seed_examples.seed_displays` does, and an archived display is found rather than
    discovered by PremHist refusing the save.

    It lives in `calc_evidence` to share `find_duplicates` rather than grow a second copy of the
    matching rules; nothing here is calc-specific."""
    ev: Dict[str, Any] = {"checked": [], "duplicates": [], "notes": [], "seconds": 0.0}
    if not enabled():
        return ev
    listf = getattr(ground, "displays", None)
    if not callable(listf):
        return ev
    b = _Budget(budget_s(), calls=2)
    notes: List[str] = ev["notes"]
    rows: List[Dict[str, Any]] = []
    keys: set = set()
    # Whether a read actually SUCCEEDED, which is the only thing that makes this a check that
    # ran. Asking the budget how many calls it has left answers a different question: a first
    # read that raised leaves calls unspent, and reporting "checked" there would let the log say
    # `duplicates: 0` about a display nothing was ever compared against - the same mistake
    # `ran_dups` exists to prevent on the calc side.
    read_ok = False
    for archived in (None, True):
        if not b.take():
            break
        try:
            # The iteration belongs INSIDE the try, not after it. A historian answering `1`
            # where a list belongs made this raise out of a function documented never to - and
            # `gather` next door was already safe, because it does its `list(...)` inside.
            got = await _g(listf, None, archived=archived, limit=1000)
            for d in list(got or []):
                if isinstance(d, dict) and _key(d.get("name")) not in keys:
                    keys.add(_key(d.get("name")))
                    rows.append(dict(d, _archived=bool(archived)))
            read_ok = True
        except Exception as e:
            if archived is None:                  # the plain read failing is worth saying once
                notes.append(f"could not check for an existing display like this one: {_why(e)}")
            break
    if read_ok:
        ev["checked"].append("duplicates")
    dups = find_duplicates(rows, name=name, outputs=[], scope=None, self_id=display_id,
                           kind="display")
    ev["duplicates"] = dups
    by_name = {_key(r.get("name")): r for r in rows}
    for d in dups[:3]:
        nm = d.get("name") or "it"
        arch = (by_name.get(_key(nm)) or {}).get("_archived")
        notes.append(f"'{nm}' {d.get('why')}"
                     + (" (archived, and an archived display still collides on name)" if arch else "")
                     + " — saving under this name will be refused")
    ev["seconds"] = round(time.monotonic() - b.t0, 3)
    return ev


def _why(e: Exception) -> str:
    msg = str(e) or e.__class__.__name__
    return msg[:200]


def _problem(p: Any) -> str:
    if not isinstance(p, dict):
        return str(p)[:160]
    return str(p.get("message") or p.get("code") or p)[:160]


__all__ = ["gather", "gather_display", "find_duplicates", "enabled", "dry_run_enabled",
           "window", "budget_s",
           "ENABLED_ENV", "DRY_RUN_ENV", "WINDOW_ENV", "BUDGET_ENV",
           "DEFAULT_WINDOW", "DEFAULT_BUDGET_S", "MAX_CALLS", "MAX_ELEMENTS"]
