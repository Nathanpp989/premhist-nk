"""
calc_describe_log.py — a local outcome log of every PremCalc Describe request (design_calc.md R246).

So we can learn from real use (Jim, 2026-10-23): one JSON line per `calc_authoring.draft_calc`
call, appended to a LOCAL file — never the network (air-gapped rule), never raising (a log must not
break drafting). The engine writes it, so every caller (the viewer through UI3, a headless caller)
is logged the same way.

Path: env `PREMALYTICS_CALC_DESCRIBE_LOG` (a file path; `off` / `0` / empty-after-strip disables
it), else `<product root>/logs/calc_describe_log.jsonl` (the convention of the other PremAlytics
logs: an env override, else a file under the product; `logs/` is git-ignored).

A line: `{ts, scope, calc, scope_try, keep_scope, request, outcome, code, headline, scope_proposal,
choices, scope_change, body, model, run_id, seconds, repairs, notes}` — `outcome` is one of `draft`,
`scope_proposal`, `choose_scope`, `needs_limits`, `refusal`, `error`. The request is the person's own
text (capped at 2,000 characters); nothing else from the plant is written (no data values).
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Dict, Optional

ENV = "PREMALYTICS_CALC_DESCRIBE_LOG"
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_PATH = os.path.join(_ROOT, "logs", "calc_describe_log.jsonl")
_LOCK = threading.Lock()

# `bad_request` was absent here, so it fell through to "error" - a tester pressing Describe with an
# empty box was recorded identically to an engine crash. That inflates the one number a QA pass is
# trying to establish, so it is now its own outcome, as it already is in display_describe_log.
# `llm_unavailable` is deliberately still "error": the model not answering IS a failure.
_OUTCOME = {"scope_proposal": "scope_proposal", "choose_scope": "choose_scope", "needs_limits": "needs_limits",
            "no_draft": "refusal", "too_broad": "refusal", "bad_request": "bad_request",
            # Named rather than left to fall through to "error", so the report can count the
            # times the engine BROKE separately from the times it declined. They used to be the
            # same word because they were the same code.
            "internal_error": "internal_error"}

# The shared writer: per-field caps, a line backstop, and rotation at a size cap. Guarded, because
# calc_authoring imports THIS module unguarded - a missing describe_log_io must cost the caps, not
# calc Describe itself. The fallback is the behaviour this file had before: a plain uncapped append.
try:
    from . import describe_log_io as _io
except Exception:                                                    # noqa: BLE001
    _io = None                                                       # type: ignore[assignment]


def _text(v, chars=2000):
    if _io is not None:
        return _io.text(v, chars)
    return (str(v)[:chars] if v else None)


def _items(v, limit=20, chars=1000):
    if _io is not None:
        return _io.items(v, limit, chars)
    return list(v) if isinstance(v, (list, tuple)) and v else None


def _obj(v, chars=2000):
    if _io is not None:
        return _io.obj(v, chars)
    return v


def log_path() -> Optional[str]:
    """The file the log goes to, or None when it is turned off."""
    if _io is not None:
        return _io.resolve(ENV, DEFAULT_PATH)
    raw = os.environ.get(ENV)
    if raw is None:
        return DEFAULT_PATH
    raw = raw.strip()
    if not raw or raw.lower() in ("off", "0", "false", "no", "none"):
        return None
    return raw


MAX_DUP_NAMES = 5


def _iter(v: Any) -> list:
    """Whatever was handed in, as a list. A string, a number or anything that will not iterate
    yields nothing rather than raising - or, worse for a string, yielding its characters."""
    if v is None or isinstance(v, (str, bytes, int, float, bool)):
        return []
    try:
        return list(v)
    except Exception:                                # noqa: BLE001
        return []


def _num(v: Any) -> int:
    """An int from a field that should hold one, else 0. `int("lots")` raised here."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return 0
    try:
        return int(v)
    except (TypeError, ValueError, OverflowError):
        return 0


def evidence_summary(ev: Any) -> Optional[Dict[str, Any]]:
    """The data-backed check, as counts a report can add up (`calc_evidence.gather`'s block).

    Deliberately NOT the block itself. Its findings already reach the person through `notes`, but
    prose in a free-text field cannot answer the one question a QA campaign most wants to ask -
    *how many drafts in this pass duplicated a calc that already existed?* Counts can. Names are
    kept too, capped, because the answer "three" leads straight to "which three"."""
    if not isinstance(ev, dict):
        return None
    # An empty or unrecognisable block is NOT a check that found nothing: reporting it as
    # "duplicates: 0" would let a report count a pass that never ran as a clean one.
    if not any(k in ev for k in ("checked", "duplicates", "history", "dry_run")):
        return None
    dups = [d for d in _iter(ev.get("duplicates")) if isinstance(d, dict)]
    hist = ev.get("history") if isinstance(ev.get("history"), dict) else {}
    calc = hist.get("calc") if isinstance(hist.get("calc"), dict) else {}
    per = [e for e in _iter(hist.get("elements")) if isinstance(e, dict)]
    dry = ev.get("dry_run") if isinstance(ev.get("dry_run"), dict) else {}
    why = dry.get("why")
    if not dry:
        state = None
    elif dry.get("ran"):
        state = "ran"
    # `why` is a string everywhere `gather` sets it - and this function is handed whatever is in
    # `result["evidence"]`, which a third-party caller or a later build decides. `None` alone made
    # this raise, and `record` catches, so the cost was the whole log line.
    elif isinstance(why, str) and why.startswith("off"):
        state = "off"
    elif "id" in dry:
        state = "no_id"
    else:
        state = "failed"
    checked = [str(c) for c in _iter(ev.get("checked"))]
    # `duplicates: 0` is reported only where the check actually RAN. A pass that could not reach
    # the calc list reports nothing here, because zero found and none looked for are different
    # facts and a report that adds them up is wrong about the one thing it exists to count.
    ran_dups = "duplicates" in checked
    out: Dict[str, Any] = {
        "checked": checked,
        "duplicates": len(dups) if ran_dups else None,
        "duplicate_names": [_text(d.get("name"), 120) for d in dups[:MAX_DUP_NAMES]],
        "plant_any": hist.get("plant_any"),
        # WHY there are no frames, carried through rather than left in the note's prose. This
        # list of keys is fixed, which is how the report came to drop `suggest_s` one bundle
        # ago: a field added upstream reaches nothing downstream until a line here says so, and
        # nothing fails while it is missing. Second time in two bundles - worth remembering that
        # every hop in this pipeline has to be told.
        "frame_writers": hist.get("frame_writers"),
        "calc_frames": _num(calc.get("frames")) if "frames" in calc else None,
        "calc_open": _num(calc.get("open")) if "open" in calc else None,
        "asset_frames": sum(_num(e.get("frames")) for e in per) if per else None,
        "assets_read": len(per) or None,
        "dry_run": state,
        "seconds": ev.get("seconds"),
    }
    return {k: v for k, v in out.items() if v not in (None, [], "")}


def outcome_of(result: Dict[str, Any]) -> str:
    if result.get("ok") is True:
        return "draft"
    return _OUTCOME.get(str(result.get("code")), "error")


def entry(request: Any, context: Optional[Dict[str, Any]], result: Dict[str, Any],
          seconds: Optional[float] = None) -> Dict[str, Any]:
    """The JSON line for one request (pure)."""
    ctx = context if isinstance(context, dict) else {}
    auth = result.get("authoring") if isinstance(result.get("authoring"), dict) else {}
    doc = result.get("document") if isinstance(result.get("document"), dict) else {}
    out = outcome_of(result)
    headline = result.get("reason") or result.get("error")
    if out == "draft":
        headline = result.get("intent") or headline
    secs = result.get("seconds") if isinstance(result.get("seconds"), (int, float)) else seconds
    return {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "scope": ctx.get("scope"),
        "calc": ctx.get("calc"),
        "scope_try": ctx.get("scope_try"),
        "keep_scope": bool(ctx.get("keep_scope")) or None,
        "request": str(request if request is not None else "")[:2000],
        "outcome": out,
        "code": result.get("code") if out != "draft" else None,
        "headline": _text(headline, 600),
        # Capped: a model reply can make any of these three arbitrarily long, and one line of this
        # file used to be able to reach a megabyte. Capped WITHOUT re-typing: an object stays an
        # object while it fits, so anything reading these fields still finds the shape it expects.
        "scope_proposal": _obj(result.get("scope_proposal")),
        "choices": _items(result.get("choices")),
        "scope_change": result.get("scope_change"),
        "body": (_text(doc.get("body"), (_io.BODY_CHARS if _io is not None else 20000))
                 if out in ("draft", "scope_proposal", "needs_limits") else None),
        "model": auth.get("model"),
        "run_id": auth.get("run_id"),
        "seconds": round(float(secs), 3) if isinstance(secs, (int, float)) else None,
        "repairs": auth.get("repairs"),
        # Where the seconds went: ground / model / validate / evidence / other. One run took 33
        # minutes and nothing recorded which part of a request was which, so the first guesses
        # at what to make faster were all made from reading code instead of from data.
        "spent": auth.get("spent") if isinstance(auth.get("spent"), dict) else None,
        "evidence": evidence_summary(result.get("evidence")) or None,
        "notes": _items(result.get("notes")),
        # Which guards spoke. The ids live on the note objects only while they are in
        # process - read back from this file a note is an ordinary string - so they are
        # recorded here, where the objects are still in hand. This is what lets
        # describe-report say which rule fires most, and so which ones earn their place.
        "rules": _rules_fired(result.get("notes")),
        # ...and WHAT each of them said. `rules` and `notes` reach disk as two lists with the
        # mapping thrown away, so a rule with more than one branch records that it fired and
        # never which branch. See calc_scope.rule_notes.
        "rule_notes": _rule_notes(result.get("notes")),
        # The one place a traceback is kept. routes_common strips it from the answer, because an
        # operator should not be shown a stack trace - but without it anywhere, a crash served as
        # a refusal gives a type name and no file and no line, which is what every one of this
        # stretch's four hidden defects gave.
        "traceback": _text(result.get("traceback"), 4000) or None,
    }


def _rule_notes(notes: Any) -> Optional[dict]:
    """rule id -> the text that rule produced, or None. Never raises."""
    try:
        from . import calc_scope as _cs
        got = _cs.rule_notes(notes)
        return got or None
    except Exception:                                # noqa: BLE001
        return None


def _rules_fired(notes: Any) -> Optional[list]:
    """The rule ids behind these notes, or None when nothing is tagged. Never raises: a log line
    must not be the reason a draft fails."""
    try:
        from . import calc_scope as _cs
        got = _cs.rules_fired(notes)
        return got or None
    except Exception:                                # noqa: BLE001
        return None

def record(request: Any, context: Optional[Dict[str, Any]], result: Dict[str, Any],
           seconds: Optional[float] = None) -> Optional[str]:
    """Appends the line; returns the path written, or None (off, or the write failed). Never raises."""
    try:
        path = log_path()
        if path is None:
            return None
        e = entry(request, context, result, seconds)
        if _io is not None:
            return _io.append(path, _io.line_of(e), _LOCK)
        line = json.dumps(e, ensure_ascii=False, default=str)
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        with _LOCK:
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        return path
    except Exception:
        return None


__all__ = ["record", "entry", "log_path", "outcome_of", "evidence_summary", "ENV", "DEFAULT_PATH"]
