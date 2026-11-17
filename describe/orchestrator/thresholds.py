"""Numbers a person did not give.

§10.36.20: a limit number the request does not state is never sent to PremHist — limits are
chosen by a person, from a period of stable operation. The rule was enforced in one place at a
time and kept being missed in the next:

  r26  `_limit_guard` policed an SQC chart's `limits` object. A threshold in the calc BODY -
       `when TagAvg('Bearing Temp','-1h','now') > 90` - was guarded by nothing, so twelve
       magnitude words ("hot", "warm", "higher than usual", "high", "normal", "low") each
       shipped a number the model had chosen, with nothing in the result to question.
  r28  The same number in a DISPLAY's colour rule - `{"when": {"above": "90"}, "then": "red"}` -
       was guarded by nothing either. That one is worse: a colour band is read by an operator as
       "this is bad", at a threshold nobody set.

So the definition lives here, once, and both engines call it. A rule enforced in one engine and
not the other is exactly the defect this module exists to stop.

Nothing here imports either engine: `objective_numbers` takes the unit CLASS as an argument
rather than classifying the unit itself, so calc_authoring can own `_unit_class` without a cycle.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence

NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")

# A threshold compared against in a calc BODY. A body legitimately holds numbers that are not
# thresholds - TagAvg('Flow','-1h','now'), a subgroup n, a /3600 conversion - so only a
# COMPARISON OPERAND counts.
_CMP_NUM_RE = re.compile(r"(?:>=|<=|!=|==|>|<)\s*(-?\d+(?:\.\d+)?)")
_NUM_CMP_RE = re.compile(r"(-?\d+(?:\.\d+)?)\s*(?:>=|<=|!=|==|>|<)")

# "Below freezing" is NOT a judgement about a plant: it is 0 degC / 32 degF / 273.15 K, and which
# one depends on the tag. On the pH scale, neutral is 7 and "acidic"/"alkaline" mean below and
# above it - the definition of the scale, not a local view. (Strictly 7 is neutral at 25 degC;
# the shift with temperature is far below any threshold a person would set here.) Words like
# "hot", "high", "room temperature" or "very acidic" fix no number and get no entry.
FREEZING_RE = re.compile(r"\b(?:below\s+freezing|freezing|sub-?zero|frozen)\b", re.I)
PH_ANCHOR_RE = re.compile(r"\b(?:neutral|acidic|acidity|alkaline|alkalinity|basicity|base|acid)\b",
                          re.I)


# A number a person writes is not always a bare decimal. Each of these was a FALSE POSITIVE:
# the person stated the threshold, `all_numbers_in` could not see it, and the guard asked for a
# number that was already on the screen. None of them was dangerous - asking is the safe
# direction - but a guard that nags on correct input is a guard that gets switched off.
_THOUSANDS_RE = re.compile(r"\b\d{1,3}(?:[,\u00a0 ]\d{3})+(?:\.\d+)?\b")
_SCI_RE = re.compile(r"\b\d+(?:\.\d+)?[eE][+-]?\d+\b")

_ONES = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
         "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
         "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
         "nineteen": 19}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fourty": 40, "fifty": 50, "sixty": 60,
         "seventy": 70, "eighty": 80, "ninety": 90}
_SCALE = {"hundred": 100, "thousand": 1000}
_WORD_RE = re.compile(r"[a-z]+", re.I)


def _spelled_numbers(text: str) -> set:
    """Numbers written as words: "ninety", "ninety-five", "two hundred", "fifteen hundred"."""
    out: set = set()
    words = [w.casefold() for w in _WORD_RE.findall(text or "")]
    i, n = 0, len(words)
    while i < n:
        w = words[i]
        if w not in _ONES and w not in _TENS:
            i += 1
            continue
        total = 0.0
        run = 0.0
        while i < n:
            w = words[i]
            if w in _ONES:
                run += _ONES[w]
            elif w in _TENS:
                run += _TENS[w]
            elif w in _SCALE and run:
                run *= _SCALE[w]
                if _SCALE[w] == 1000:
                    total += run
                    run = 0.0
            elif w == "and" and (run or total):
                pass
            else:
                break
            i += 1
        val = total + run
        if val:
            out.add(float(val))
    return out


def all_numbers_in(text: Any) -> set:
    """EVERY number the request writes, by magnitude.

    Deliberately not the SQC helper `_numbers_in`, which is gated on a limit cue ("limits 44 to
    56") and so reports "not stated" even for "above 90". The question here is only whether the
    person wrote this number at all - in any of the ways a person writes one."""
    t = str(text or "")
    out: set = set()
    # Grouped and exponent forms first, and the span is then blanked so the plain scan cannot
    # also read "1,500" as 1 and 500 - which would quietly ACCEPT a model that drafted 500.
    for rx, conv in ((_THOUSANDS_RE, lambda x: float(re.sub(r"[,\u00a0 ]", "", x))),
                     (_SCI_RE, float)):
        for m in list(rx.finditer(t)):
            try:
                out.add(abs(conv(m.group(0))))
            except (ValueError, OverflowError):
                continue
            t = t[:m.start()] + " " * (m.end() - m.start()) + t[m.end():]
    for m in NUM_RE.finditer(t):
        try:
            out.add(abs(float(m.group(0))))
        except ValueError:
            continue
    out |= _spelled_numbers(str(text or ""))
    return out


def body_thresholds(body: Any) -> List[float]:
    """The numbers a calc body COMPARES against, in order, without repeats."""
    out: List[float] = []
    for rx in (_CMP_NUM_RE, _NUM_CMP_RE):
        for m in rx.finditer(str(body or "")):
            try:
                v = abs(float(m.group(1)))
            except ValueError:
                continue
            if v not in out:
                out.append(v)
    return out


def _rule_number(v: Any) -> Optional[float]:
    """A display rule's threshold, which travels in the lossless value form (API.md §9.1):
    {"kind": "f64", "text": "90", "bits": "..."} - or a plain string before that conversion."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, dict):
        v = v.get("text")
    if isinstance(v, (int, float)):
        try:
            return abs(float(v))
        except (TypeError, ValueError, OverflowError):
            return None
    if isinstance(v, str):
        m = NUM_RE.fullmatch(v.strip())
        if m:
            try:
                return abs(float(m.group(0)))
            except ValueError:
                return None
    return None


def rule_thresholds(doc: Any) -> List[Dict[str, Any]]:
    """Every colour-rule threshold in a display, with where it sits.

    Each entry: {value, symbol, label, side} where side is "above" or "below". A rule keyed on a
    `state` carries no number and is not one of these."""
    out: List[Dict[str, Any]] = []
    syms = (doc or {}).get("symbols") if isinstance(doc, dict) else None
    if not isinstance(syms, list):
        return out
    for s in syms:
        if not isinstance(s, dict):
            continue
        rules = s.get("rules")
        if not isinstance(rules, list):
            continue
        for i, rule in enumerate(rules):
            if not isinstance(rule, dict):
                continue
            when = rule.get("when")
            if not isinstance(when, dict):
                continue
            for side in ("above", "below"):
                v = _rule_number(when.get(side))
                if v is not None:
                    out.append({"value": v, "symbol": s, "rule": rule, "index": i, "side": side,
                                "label": str(s.get("label") or s.get("id") or "a symbol")})
    return out


def temp_scale(units: Optional[str]) -> Optional[str]:
    """'C', 'F' or 'K' - or None when the unit string does not positively say which."""
    u = str(units or "").strip().lower()
    for junk in ("°", "deg", ".", " ", "_"):
        u = u.replace(junk, "")
    if u in ("f", "fahrenheit"):
        return "F"
    if u in ("k", "kelvin"):
        return "K"
    if u in ("c", "celsius", "centigrade"):
        return "C"
    return None


def objective_numbers(request: Any, units: Optional[str], unit_class: Optional[str]) -> set:
    """Numbers a word in the request fixes BY DEFINITION rather than by local judgement.

    `unit_class` is passed in rather than derived, so this module needs no engine import."""
    out: set = set()
    text = str(request or "")
    if unit_class == "ph" and PH_ANCHOR_RE.search(text):
        out.add(7.0)
    if unit_class == "temperature" and FREEZING_RE.search(text):
        scale = temp_scale(units)
        if scale == "F":
            out.add(32.0)
        elif scale == "K":
            out.add(273.15)
        elif scale == "C":
            out.add(0.0)
    return out


def unstated(values: Sequence[float], request: Any, units: Optional[str] = None,
             unit_class: Optional[str] = None) -> List[float]:
    """Of these thresholds, the ones the person neither wrote nor fixed by definition."""
    allowed = all_numbers_in(request) | objective_numbers(request, units, unit_class)
    out: List[float] = []
    for v in values:
        if v not in allowed and v not in out:
            out.append(v)
    return out


def fmt_num(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else f"{v:g}"

# ── what THIS plant reads a quantity in ───────────────────────────────

MAX_SITE_ROWS = 2000               # attribute rows scanned for the plant's own convention


def norm_unit(u: Any) -> str:
    return str(u or "").strip().casefold().replace(" ", "")


def site_units(rows: Sequence[Dict[str, Any]], quantity: Any,
               classify: Any) -> "tuple[set, List[str]]":
    """The unit classes, and the unit strings, that attributes naming this quantity carry here.

    The static vocabulary says what a word means in general; this says what it means HERE. It is
    why `length`, `volume` and `mass` can be left unenforced globally - "head" is metres on one
    site and kPa on the next - and why a quantity nothing classifies (turbidity in NTU) can be
    checked at all.

    Matched on the package's own stems rather than substrings: "flow rate" must not match "Rated
    Power", and "temperature" must match "Bearing Temp". The raw unit string is kept beside the
    class because NTU has no class, which is exactly the case this exists for.

    `classify` is passed in so this module needs no engine import."""
    try:
        from . import calc_scope as _cs
    except Exception:                                # noqa: BLE001
        return set(), []
    want = {w for w in _cs.stems(str(quantity or "")) if len(w) > 2}
    if not want:
        return set(), []
    return site_support(rows, quantity, classify)[:2]


def site_support(rows: Sequence[Dict[str, Any]], quantity: Any,
                 classify: Any) -> "tuple[set, List[str], int]":
    """`site_units`, plus HOW MANY of the plant's attributes back it.

    The unit strings are deduplicated - a plant with nine levels in % reports ['%'] - so nothing
    in the pair said whether a convention rested on nine attributes or on one. That did not
    matter while the convention could only ADD a refusal, because a thin convention simply never
    fired. It matters now that the plant can also OVERRIDE the static vocabulary: one stray
    attribute must not be able to unlock that, so the caller needs the count."""
    try:
        from . import calc_scope as _cs
    except Exception:                                # noqa: BLE001
        return set(), [], 0
    want = {w for w in _cs.stems(str(quantity or "")) if len(w) > 2}
    if not want:
        return set(), [], 0
    classes: set = set()
    units: List[str] = []
    n = 0
    for r in list(rows or [])[:MAX_SITE_ROWS]:
        if not isinstance(r, dict):
            continue
        name = str(r.get("name") or "")
        if not name or not (want & set(_cs._name_tokens(name))):
            continue
        u = r.get("units")
        if not str(u or "").strip():
            continue
        n += 1
        try:
            c = classify(u)
        except Exception:                            # noqa: BLE001
            c = None
        if c:
            classes.add(c)
        if str(u) not in units:
            units.append(str(u))
    return classes, units, n


def contradicts_site(units: Any, got_class: Any, site_classes: set,
                     site_units_raw: Sequence[str]) -> bool:
    """True when this tag's unit is neither a class nor a unit string the plant uses for the word.

    The first version asked whether the STATIC vocabulary agreed with the plant, which is a
    different question and meant the check never fired once."""
    here = {norm_unit(u) for u in (site_units_raw or [])}
    if not site_classes and not here:
        return False                                 # the plant has no convention to go on
    if got_class and got_class in site_classes:
        return False
    return norm_unit(units) not in here
