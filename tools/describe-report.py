"""describe-report.py - what the two Describe outcome logs actually say.

The logs are the only durable record of a QA campaign: the viewer forgets a Describe as soon as the
tab closes. Until now nothing read them except `diagnose-describe.ps1`, which prints the last three
lines. This answers the questions a QA pass actually asks.

Run it with the bundled Python, from the install folder:

    cd %LOCALAPPDATA%\\PremHist-QA
    python-describe\\python.exe tools\\describe-report.py

or, from anywhere:

    tools\\describe-report.cmd --since 2026-11-01 --csv report

Options:
  --logs DIR       the logs folder          (default: <install>\\logs, found from this file)
  --since DATE     only requests on or after this UTC date (YYYY-MM-DD, or a full timestamp)
  --until DATE     only requests on or before it
  --engine WHICH   calcs | displays | both (default both)
  --top N          how many entries in each ranked list      (default 10)
  --budget S       the drafting budget, for the "over budget" count  (default: read from the
                   engines when they are importable, else 150)
  --csv DIR        also write one CSV per engine into DIR, for a spreadsheet
  --json           print the whole report as JSON instead of text
  --full           do not truncate the refusal and error lists

It reads only. It starts nothing, needs no Ollama, no running PremHist and no network, and it
never writes to the logs. Rotated generations (`*.prev.jsonl`) are included, oldest first.

A line it cannot parse is counted and skipped, not fatal: a log can be cut mid-write if the
service was killed, and one bad line should not cost you the report.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
from collections import Counter
from typing import Any, Dict, List, Optional, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_BUDGET_S = 150.0

ENGINES = (
    ("calcs", "calc_describe_log.jsonl"),
    ("displays", "display_describe_log.jsonl"),
)

# Outcomes that mean "Describe produced something", per engine. Everything else is a non-draft.
# What the engine actually handed the person. A `scope_proposal` is a COMPLETE, valid draft with
# its readback, withheld from being applied until the person clicks the scope - R240: a draft for
# a scope the person did not pick is a proposal, never applied without their click. Counting it
# as nothing produced made the report say "0 of 6 (0% drew or drafted something)" about six
# requests that each drew a full calc. That is a statistic disagreeing with what the person was
# handed, which is worse than no statistic.
#
# `needs_limits` is NOT here: it carries a document too, but the engine is deliberately refusing
# to let that document stand until a number it will not invent is supplied.
PRODUCED = {"draft", "edit", "scope_proposal"}
# Produced, but not finished: one click or one answer away. Reported on its own line so the rate
# above cannot flatter itself by burying them.
AWAITING = {"scope_proposal": "a scope to click", "needs_limits": "a number to supply",
            "choose_scope": "a choice between scopes"}
# Outcomes that are the tester's input, not the engine's fault - counted apart from errors.
NOT_ENGINE_FAULT = {"bad_request"}


# ── reading ───────────────────────────────────────────────────────────

def generations(logs_dir: str, name: str) -> List[str]:
    """The log and its rotated previous generation, oldest first, only those that exist."""
    stem = name[:-6] if name.endswith(".jsonl") else name
    out = []
    for cand in (stem + ".prev.jsonl", name):
        p = os.path.join(logs_dir, cand)
        if os.path.isfile(p):
            out.append(p)
    return out


def read_lines(paths: List[str]) -> Tuple[List[Dict[str, Any]], int]:
    """Every entry across the generations, plus how many lines could not be parsed."""
    rows: List[Dict[str, Any]] = []
    bad = 0
    for p in paths:
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        bad += 1
                        continue
                    if isinstance(obj, dict):
                        rows.append(obj)
                    else:
                        bad += 1
        except OSError:
            continue
    return rows, bad


def in_window(row: Dict[str, Any], since: Optional[str], until: Optional[str]) -> bool:
    ts = str(row.get("ts") or "")
    if since and ts < since:
        return False
    if until and ts[:len(until)] > until:
        return False
    return True


def norm_date(v: Optional[str], end: bool = False) -> Optional[str]:
    """`2026-11-01` becomes a timestamp bound; a full timestamp is used as given."""
    if not v:
        return None
    v = v.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        return v + ("T99" if end else "T00:00:00Z")
    return v


# ── summarising ───────────────────────────────────────────────────────

def pct(values: List[float], q: float) -> Optional[float]:
    """The q-th percentile by nearest rank. No numpy: this ships on an embeddable Python."""
    if not values:
        return None
    s = sorted(values)
    if len(s) == 1:
        return s[0]
    k = min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))
    return s[k]


def evidence_totals(rows: List[Dict[str, Any]], top: int) -> Optional[Dict[str, Any]]:
    """What the data-backed check found across the whole pass, or None when no entry carries one.

    The one question a QA campaign asks that nothing could answer before: how many of these drafts
    duplicated a calc that already existed, and which. A log written by a build without the
    evidence pass simply has no `evidence` key, and this returns None rather than a row of zeros -
    an absent check and a check that found nothing must not read the same."""
    seen = [r.get("evidence") for r in rows if isinstance(r.get("evidence"), dict)]
    if not seen:
        return None
    names: Counter = Counter()
    for e in seen:
        for n in e.get("duplicate_names") or []:
            if isinstance(n, str) and n.strip():
                names[n.strip()] += 1
    def total(key: str) -> int:
        return sum(int(e[key]) for e in seen
                   if isinstance(e.get(key), int) and not isinstance(e.get(key), bool))
    dry = Counter(str(e["dry_run"]) for e in seen if e.get("dry_run"))
    with_dups = sum(1 for e in seen if int(e.get("duplicates") or 0) > 0)
    # A zero only means something where the historian records frames at all (calc_evidence makes
    # the same distinction before it speaks): otherwise "no frames on this asset" is vacuous.
    any_frames = [e for e in seen if e.get("plant_any") is True]
    return {
        "checked": len(seen),
        "with_duplicates": with_dups,
        "duplicate_names": dict(names.most_common(top)),
        "historian_records_frames": (bool(any_frames) if any(("plant_any" in e) for e in seen)
                                     else None),
        # WHY there are none. 0 writers is the plant's shape; N writers and no frames is a
        # historian that has stopped. max() rather than a sum: this is "did any request see a
        # frame calc", and None (the calc list was never read) is a third answer, not a zero.
        "frame_writers": (max([int(e["frame_writers"]) for e in seen
                               if isinstance(e.get("frame_writers"), int)
                               and not isinstance(e.get("frame_writers"), bool)] or [0])
                          if any(isinstance(e.get("frame_writers"), int)
                                 and not isinstance(e.get("frame_writers"), bool) for e in seen)
                          else None),
        "calc_frames": total("calc_frames"),
        "calc_open": total("calc_open"),
        "asset_frames": total("asset_frames"),
        "dry_runs": dict(dry.most_common()),
    }


def _rule_text() -> Dict[str, str]:
    """What each rule id means, read from the engine rather than restated here - a second copy
    of this table would be wrong within a round."""
    try:
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        sys.path.insert(0, os.path.join(here, "describe"))
        from orchestrator import calc_scope as _cs
        return dict(_cs.RULES)
    except Exception:                                # noqa: BLE001
        return {}


RULE_TEXT: Dict[str, str] = _rule_text()

def _spent_median(rows: List[Dict[str, Any]]) -> Optional[Dict[str, float]]:
    """The median of each phase over the requests that recorded one, or None.

    Per phase rather than per request: a request that spent 90 s in the model and one that spent
    90 s waiting for the plant are the same number in `elapsed_s` and want opposite fixes."""
    # The phase names come from the ROWS, not from a list written here. A hardcoded tuple dropped
    # `suggest_s` the moment it existed: the report read the file, computed nothing for the new
    # phase and printed a breakdown that looked complete. The engines decide what phases they
    # have - the display engine has no `validate_s` and the calc engine no `suggest_s` - so the
    # only list that cannot go stale is the one the file itself carries.
    ORDER = ("ground_s", "model_s", "validate_s", "evidence_s", "suggest_s", "other_s")
    got: Dict[str, List[float]] = {}
    for r in rows:
        sp = r.get("spent")
        if not isinstance(sp, dict):
            continue
        for k, v in sp.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                got.setdefault(str(k), []).append(float(v))
    # Known phases first, in the order a reader thinks about them, then anything a future engine
    # adds, then the two summary figures last.
    keys = ([k for k in ORDER if k in got]
            + sorted(k for k in got if k not in ORDER and k != "slowest_call_s")
            + (["slowest_call_s"] if "slowest_call_s" in got else []))
    got = {k: got[k] for k in keys}
    if not any(got.values()):
        return None
    return {k: round(pct(sorted(v), 0.5), 2) for k, v in got.items() if v}


def summarise(name: str, rows: List[Dict[str, Any]], bad: int, budget: float,
              top: int) -> Dict[str, Any]:
    secs = [float(r["seconds"]) for r in rows
            if isinstance(r.get("seconds"), (int, float)) and not isinstance(r.get("seconds"), bool)]
    # An entry with no `outcome` is a malformed line, not an engine state: counted and reported
    # apart, so it can never be read as something Describe did. (A log cut mid-write, or a line
    # from a future version, both land here.)
    malformed = sum(1 for r in rows if not r.get("outcome"))
    outcomes = Counter(str(r["outcome"]) for r in rows if r.get("outcome"))
    produced = sum(n for o, n in outcomes.items() if o in PRODUCED)
    errors = [r for r in rows if str(r.get("outcome")) == "error"]
    refusals = [r for r in rows if str(r.get("outcome")) == "refusal"]
    unmatched: Counter = Counter()
    for r in rows:
        # `or []` is not a guard: a truthy non-iterable (a log line carrying `missing: 1`, from a
        # crash mid-write or another version) passed straight through and raised here, taking the
        # WHOLE report down over one bad row. This tool exists to read logs nobody can vouch for.
        names = r.get("unmatched") or r.get("missing") or []
        if isinstance(names, (str, bytes, int, float, bool)):
            continue
        try:
            names = list(names)
        except Exception:                            # noqa: BLE001
            continue
        for n in names:
            if isinstance(n, str) and n.strip() and not n.startswith("...["):
                unmatched[n.strip()] += 1
    glyphs: Counter = Counter()
    for r in rows:
        g = r.get("glyphs")
        if isinstance(g, dict):
            for k, v in g.items():
                if isinstance(v, int):
                    glyphs[str(k)] += v
    # Which guards actually spoke, and how often. Until r36 every note was an anonymous
    # sentence, so there was no way to tell a rule that earns its place from one that is noise:
    # the only evidence about a false positive is how often a rule fires in the field, and
    # nothing counted. A rule that fires on nearly every request is either load-bearing or
    # broken, and either way it is worth knowing which.
    fired: Counter = Counter()
    tagged = 0
    for r in rows:
        rr = r.get("rules")
        if not isinstance(rr, list):
            continue
        hit = False
        for k in rr:
            if isinstance(k, str) and k.strip():
                fired[k.strip()] += 1
                hit = True
        tagged += 1 if hit else 0
    symbols = [int(r["symbols"]) for r in rows if isinstance(r.get("symbols"), int)]
    repairs = Counter(int(r["repairs"]) for r in rows if isinstance(r.get("repairs"), int))
    models = Counter(str(r["model"]) for r in rows if r.get("model"))
    # Only real timestamps bound the window: an entry missing `ts` would otherwise sort to the
    # front as the empty string and report the campaign as starting at nothing.
    stamps = sorted(s for s in (str(r.get("ts") or "").strip() for r in rows) if s)
    counted = len(rows) - malformed
    ev = evidence_totals(rows, top)
    return {
        "evidence": ev,
        "engine": name,
        "requests": len(rows),
        "counted": counted,
        "malformed_entries": malformed,
        "unparsable_lines": bad,
        "first": (stamps[0] if stamps else None),
        "last": (stamps[-1] if stamps else None),
        "outcomes": dict(outcomes.most_common()),
        "produced": produced,
        "produced_rate": (round(produced / counted, 3) if counted else None),
        "seconds": {
            "n": len(secs),
            "median": (round(pct(secs, 0.5), 1) if secs else None),
            "p95": (round(pct(secs, 0.95), 1) if secs else None),
            "max": (round(max(secs), 1) if secs else None),
            "over_budget": sum(1 for s in secs if s > budget),
            "budget_s": budget,
        },
        # WHERE THE SECONDS WENT, across every request in the window. A guard run took 33
        # minutes and the only numbers on an answer were how long it took in total and how many
        # model calls it made - so "what should we make faster" was answered by reading code and
        # guessing, three times, wrongly. The median of each part says which one to look at.
        "spent_median": _spent_median(rows),
        # HOW MANY ROWS THE BREAKDOWN CAME FROM. The first field run of this report printed
        # "seconds median 48.0" over 83 requests and "spent model 68.75" over the subset of them
        # that carried a breakdown at all, with nothing saying the two were different
        # populations - so the headline total was LOWER than one of its own parts and the report
        # read as if it were contradicting itself. A median whose sample size is invisible is a
        # number that cannot be checked.
        "spent_rows": sum(1 for r in rows if isinstance(r.get("spent"), dict)),
        "models": dict(models.most_common()),
        "repairs": {str(k): v for k, v in sorted(repairs.items())},
        "rules_fired": dict(fired.most_common()),
        "requests_with_a_rule": tagged,
        "rule_rate": (round(tagged / counted, 3) if counted else None),
        "symbols_median": (int(pct(symbols, 0.5)) if symbols else None),
        "top_glyphs": dict(glyphs.most_common(top)),
        "top_unmatched": dict(unmatched.most_common(top)),
        "refusals": [_brief(r) for r in sorted(refusals, key=_ts, reverse=True)],
        "errors": [_brief(r) for r in sorted(errors, key=_ts, reverse=True)],
        "bad_requests": outcomes.get("bad_request", 0),
    }


def _ts(r: Dict[str, Any]) -> str:
    return str(r.get("ts") or "")


def _brief(r: Dict[str, Any]) -> Dict[str, Any]:
    return {"ts": r.get("ts"), "code": r.get("code"), "request": r.get("request"),
            "headline": r.get("headline"), "seconds": r.get("seconds"),
            "model": r.get("model"), "run_id": r.get("run_id")}


# ── printing ──────────────────────────────────────────────────────────

def cut(s: Any, n: int) -> str:
    s = "" if s is None else str(s).replace("\n", " ")
    return s if len(s) <= n else s[: n - 1] + "~"


def mix(outcomes: Dict[str, int]) -> str:
    return "  ".join(f"{k} {v}" for k, v in outcomes.items()) or "none"


def ranked(d: Dict[str, int]) -> str:
    return ", ".join(f"{k} ({v})" for k, v in d.items()) or "none"


def print_text(report: Dict[str, Any], top: int, full: bool) -> None:
    W = 78
    print("=" * W)
    print("PremHist Describe report")
    print(f"logs   : {report['logs_dir']}")
    win = report.get("window") or {}
    if win.get("since") or win.get("until"):
        print(f"window : {win.get('since') or 'start'} .. {win.get('until') or 'now'}")
    print()

    any_rows = False
    for s in report["engines"]:
        print(f"{s['engine']}")
        if not s["requests"]:
            why = "no log file yet" if not s["files"] else "no requests in this window"
            print(f"  {why}")
            print()
            continue
        any_rows = True
        span = (f"{cut(s['first'], 20)} .. {cut(s['last'], 20)}" if s["first"]
                else "no timestamps")
        print(f"  requests   {s['counted']}   ({span})")
        print(f"  outcomes   {mix(s['outcomes'])}")
        if s["produced_rate"] is not None:
            print(f"  produced   {s['produced']} of {s['counted']}  "
                  f"({s['produced_rate'] * 100:.0f}% drew or drafted something)")
        sec = s["seconds"]
        if sec["n"]:
            line = (f"  seconds    median {sec['median']}   p95 {sec['p95']}   max {sec['max']}")
            if sec["over_budget"]:
                line += f"   OVER the {sec['budget_s']:.0f}s budget: {sec['over_budget']}"
            print(line)
        # WHERE THE SECONDS WENT. Computed since r54 and, until r62, printed nowhere: it reached
        # `--json` and the default text report said nothing about it. So seven bundles of work
        # putting phase timings on every answer produced a number this tool collected, stored and
        # declined to show - the same shape of defect as r57, in the same tool, found the first
        # time anyone ran it end to end.
        #
        # Biggest phase first, because the question being asked is "what should we make faster".
        sp = s.get("spent_median")
        n_sp = s.get("spent_rows") or 0
        if isinstance(sp, dict) and sp:
            phases = sorted(((k, v) for k, v in sp.items() if k != "slowest_call_s"),
                            key=lambda kv: -kv[1])
            print("  spent      " + "  ".join(f"{k[:-2]} {v}" for k, v in phases)
                  + f"   (medians over {n_sp} of {s['counted']} request(s), seconds)")
            if "slowest_call_s" in sp:
                print(f"             slowest single model call {sp['slowest_call_s']}")
            # The two medians above come from different populations whenever the window reaches
            # back past the bundle that added the breakdown. Saying so is the difference between
            # a reader comparing them and a reader trusting them.
            if n_sp and s["counted"] and n_sp < s["counted"]:
                print(f"             the other {s['counted'] - n_sp} predate the breakdown, so "
                      "this is NOT comparable to the median above")
        elif s["counted"]:
            # Silence here read as "this engine has no phases". It means nothing in this window
            # recorded any - which is what a log written before the breakdown existed looks like.
            print("  spent      no request in this window recorded one "
                  "(logs written before the engine measured phases)")
        if s["models"]:
            print(f"  model      {ranked(s['models'])}")
        if s["repairs"]:
            print(f"  repairs    {', '.join(f'{k}: {v}' for k, v in s['repairs'].items())}")
        if s["symbols_median"] is not None:
            print(f"  drawn      median {s['symbols_median']} symbol(s) per display")
        if s["top_glyphs"]:
            print(f"  glyphs     {ranked(s['top_glyphs'])}")
        if s["top_unmatched"]:
            print(f"  unmatched  {ranked(s['top_unmatched'])}")
        waiting = [(o, n) for o, n in s["outcomes"].items() if o in AWAITING]
        if waiting:
            for _o, _n in waiting:
                print(f"  awaiting   {_n} of {s['counted']} need {AWAITING[_o]} ({_o})")
        if s.get("rules_fired"):
            print(f"  guards     {s['requests_with_a_rule']} of {s['counted']} request(s) drew "
                  f"a note ({s['rule_rate']})")
            for _k, _v in s["rules_fired"].items():
                _share = f"{_v / s['counted']:.0%}" if s["counted"] else "-"
                print(f"    {_v:>6}  {_share:>5}  {_k}  - {RULE_TEXT.get(_k, '?')}")
        ev = s.get("evidence")
        if ev:
            print(f"  evidence   checked {ev['checked']}; "
                  f"{ev['with_duplicates']} draft(s) matched an existing calc")
            if ev["duplicate_names"]:
                print(f"  duplicated {ranked(ev['duplicate_names'])}")
            if ev["historian_records_frames"] is False and ev.get("frame_writers") == 0:
                # The benign case, and by far the likelier one on a QA plant. Saying the
                # alarming sentence here sent a reader looking for a broken collector.
                print("  frames     no calc on this plant writes frames, so there is no history "
                      "to check a draft against - the plant's shape, not a historian that "
                      "stopped")
            elif ev["historian_records_frames"] is False and ev.get("frame_writers"):
                print(f"  frames     {ev['frame_writers']} calc(s) write frames and the "
                      "historian has recorded NONE in the window - worth looking at")
            elif ev["historian_records_frames"] is False:
                print("  frames     this historian recorded none in the window, so no draft "
                      "could be checked against history")
            elif ev["calc_frames"] or ev["asset_frames"]:
                print(f"  frames     {ev['calc_frames']} from the edited calc "
                      f"({ev['calc_open']} still open), {ev['asset_frames']} on the assets")
            if ev["dry_runs"]:
                print(f"  dry runs   {ranked(ev['dry_runs'])}")
        if s["unparsable_lines"] or s["malformed_entries"]:
            bits = []
            if s["unparsable_lines"]:
                bits.append(f"{s['unparsable_lines']} line(s) were not valid JSON")
            if s["malformed_entries"]:
                bits.append(f"{s['malformed_entries']} entr(y/ies) had no outcome")
            print(f"  NOTE       {'; '.join(bits)} - skipped, not counted above")
        print()

    for key, title in (("refusals", "Refusals"), ("errors", "Errors")):
        rows = [(s["engine"], r) for s in report["engines"] for r in s[key]]
        rows.sort(key=lambda er: str(er[1].get("ts") or ""), reverse=True)
        if not rows:
            continue
        shown = rows if full else rows[:top]
        print(f"{title} ({len(rows)}){'' if full or len(rows) <= top else f', newest {len(shown)}'}")
        for eng, r in shown:
            print(f"  {cut(r.get('ts'), 20):20s} {eng:8s} {cut(r.get('headline'), 44)}")
            print(f"  {'':20s} {'':8s} asked: {cut(r.get('request'), 44)}")
        if not full and len(rows) > top:
            print(f"  ... {len(rows) - len(shown)} more (--full to see them all)")
        print()

    if not any_rows:
        print("Nothing to report yet: run a Describe from the Calcs or Displays tab, then re-run this.")
        print("If you have run one, check that the logs folder above is the right one (--logs DIR).")


def write_csv(report: Dict[str, Any], out_dir: str) -> List[str]:
    os.makedirs(out_dir, exist_ok=True)
    written = []
    for s in report["engines"]:
        if not s["requests"]:
            continue
        p = os.path.join(out_dir, f"describe-{s['engine']}.csv")
        cols = ["ts", "outcome", "code", "seconds", "model", "repairs", "symbols",
                "request", "headline", "run_id"]
        with open(p, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(cols)
            for r in s["_rows"]:
                w.writerow([r.get(c) if not isinstance(r.get(c), (list, dict)) else
                            json.dumps(r.get(c), ensure_ascii=False) for c in cols])
        written.append(p)
    return written


# ── main ──────────────────────────────────────────────────────────────

def default_logs_dir() -> str:
    """<install>\\logs, derived from this file's own location (tools\\ sits beside logs\\)."""
    return os.path.join(os.path.dirname(HERE), "logs")


def engine_budget() -> float:
    """The engines' own budget when they can be imported, so the number is never invented."""
    for rel in ("describe", os.path.join("describe", "orchestrator")):
        p = os.path.join(os.path.dirname(HERE), rel)
        if os.path.isdir(p) and p not in sys.path:
            sys.path.insert(0, os.path.dirname(HERE) + os.sep + "describe")
            break
    try:
        from orchestrator import display_authoring as da      # type: ignore
        return float(getattr(da, "TOTAL_BUDGET_S", DEFAULT_BUDGET_S))
    except Exception:                                          # noqa: BLE001
        return DEFAULT_BUDGET_S


def rule_rows(rows: List[Dict[str, Any]], rule: str) -> List[Dict[str, Any]]:
    """The rows whose `rules` names this guard. The id, never the prose - a note's wording
    changes and its id does not."""
    return [r for r in rows
            if isinstance(r.get("rules"), list) and rule in [str(x) for x in r["rules"]]]


def said_what(rows: List[Dict[str, Any]],
              rule: str) -> Tuple[Counter, Counter, int]:
    """(what this rule said -> how often, what it PROBABLY said -> how often, how many unknown).

    `rule_notes` pairs an id with its own sentence and was added in r67. Older lines hold the ids
    in one list and the sentences in another with the mapping gone - which is the whole reason
    this view exists, since a rule with two branches recorded only that it had fired.

    Those lines are not simply written off. Where a request fired exactly ONE guard, every TAGGED
    note on it came from that guard, so its text is attributable - not guessed. It is still
    reported apart from the recorded pairing and labelled as inferred, because a row may also
    carry untagged notes and this view will not quietly blur the two. Where a request fired
    several guards the attribution really is gone, and that is counted as unknown rather than
    split by eye: the first two attempts at this question by hand were both wrong about their
    own arithmetic, and a tool that infers silently would make that worse, not better."""
    said: Counter = Counter()
    inferred: Counter = Counter()
    unknown = 0
    for r in rows:
        rn = r.get("rule_notes")
        text = rn.get(rule) if isinstance(rn, dict) else None
        if isinstance(text, str) and text.strip():
            said[text.strip()] += 1
            continue
        rules = [str(x) for x in (r.get("rules") or [])]
        notes = [str(n).strip() for n in (r.get("notes") or []) if str(n).strip()]
        if len(rules) == 1 and len(notes) == 1:
            inferred[notes[0]] += 1
        else:
            unknown += 1
    return said, inferred, unknown


def print_rule(report: Dict[str, Any], rule: str, top: int, full: bool) -> int:
    """One guard, across both engines: how often, what it actually said, and which requests."""
    print("=" * 78)
    print(f"PremHist Describe report - one guard")
    print(f"logs   : {report['logs_dir']}")
    print(f"rule   : {rule}")
    print()

    present: Counter = Counter()
    for s in report["engines"]:
        for r in s["_rows"]:
            for x in (r.get("rules") or []):
                present[str(x)] += 1

    if rule == "?" or rule not in present:
        if rule != "?":
            print(f"No request in this window fired {rule!r}.")
            print()
        if not present:
            print("No request in this window fired any guard at all.")
            return 1 if rule != "?" else 0
        print("The guards that DID fire here:")
        for name, n in present.most_common():
            print(f"  {n:>5}  {name}")
        return 1 if rule != "?" else 0

    total = 0
    for s in report["engines"]:
        rows = rule_rows(s["_rows"], rule)
        if not rows:
            continue
        total += len(rows)
        print(f"{s['engine']}: {len(rows)} of {s['counted']} request(s)")
        said, inferred, unknown = said_what(rows, rule)
        if said:
            print("  what it actually said:")
            for text, n in said.most_common():
                print(f"    {n:>5}  {text if full else cut(text, 92)}")
        if inferred:
            # Attributable, not guessed: these requests fired this guard and nothing else, so
            # their one tagged note came from it. Reported apart from the recorded pairing.
            print("  what it said, read off requests that fired THIS GUARD AND NO OTHER")
            print("  (these lines predate the log pairing a rule with its sentence):")
            for text, n in inferred.most_common():
                print(f"    {n:>5}  {text if full else cut(text, 92)}")
        if unknown:
            print(f"    {unknown:>5}  (not attributable: these requests fired several guards and "
                  "the log did not record which sentence came from which)")
        shown = rows if full else rows[-top:]
        print(f"  requests ({'all' if full else f'newest {len(shown)}'}):")
        for r in shown:
            print(f"    {cut(r.get('ts'), 20)}  {cut(r.get('request'), 60)}")
        print()

    print(f"{total} request(s) fired {rule} in this window.")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--logs", metavar="DIR", default=None)
    ap.add_argument("--since", metavar="DATE", default=None)
    ap.add_argument("--until", metavar="DATE", default=None)
    ap.add_argument("--engine", choices=("calcs", "displays", "both"), default="both")
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--budget", type=float, default=None)
    ap.add_argument("--csv", metavar="DIR", default=None)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--full", action="store_true")
    ap.add_argument("--rule", metavar="ID", default=None,
                    help="show the requests that fired one guard, grouped by WHAT it said "
                         "(e.g. --rule evidence.no_history); --rule ? lists the ones present")
    ap.add_argument("--out", metavar="FILE", default=None,
                    help="also write everything printed here to FILE "
                         "(default: <logs>/describe-report.txt; --out - turns it off)")
    a = ap.parse_args(argv)

    # EVERYTHING PRINTED HERE IS ALSO WRITTEN TO A FILE, for the same reason fire-guards does
    # it: on the machine this package is for, output from a child process never reaches the
    # scrollback. `python-describe\python.exe tools\describe-report.py` IS a child process, so
    # a run of this tool showed the person a blank line and nothing else - which is exactly how
    # a day was lost to a tool that was working and could not be read.
    _sink: Optional[Any] = None

    class _Tee:
        def __init__(self, stream: Any, fh: Any) -> None:
            self.stream, self.fh = stream, fh

        def write(self, text: str) -> int:
            self.stream.write(text)
            try:
                self.fh.write(text)
            except Exception:                        # noqa: BLE001 - never lose the console
                pass
            return len(text)

        def flush(self) -> None:
            for s_ in (self.stream, self.fh):
                try:
                    s_.flush()
                except Exception:                    # noqa: BLE001
                    pass

    logs_dir = os.path.abspath(a.logs or default_logs_dir())
    out_path = None if a.out == "-" else (a.out or os.path.join(logs_dir, "describe-report.txt"))
    if out_path:
        try:
            os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
            # utf-8-SIG: with a BOM. Windows PowerShell 5.1 reads a BOM-less UTF-8 file as
            # the ANSI code page, so `Get-Content logs\describe-report.txt` turned the
            # engine's own em dash into three characters of mojibake while the console
            # run beside it was correct. The file was never wrong; the reader had no way
            # to know what it was. A BOM tells it, and costs three bytes.
            _sink = open(out_path, "w", encoding="utf-8-sig")
            sys.stdout = _Tee(sys.stdout, _sink)     # type: ignore[assignment]
        except Exception:                            # noqa: BLE001 - a report beats a log of one
            _sink, out_path = None, None
    budget = a.budget if a.budget is not None else engine_budget()
    since, until = norm_date(a.since), norm_date(a.until, end=True)

    if not os.path.isdir(logs_dir):
        print(f"No logs folder at {logs_dir}")
        print("Pass the right one:  --logs \"C:\\path\\to\\PremHist-QA\\logs\"")
        return 1

    summaries = []
    for name, fname in ENGINES:
        if a.engine != "both" and a.engine != name:
            continue
        files = generations(logs_dir, fname)
        rows, bad = read_lines(files)
        rows = [r for r in rows if in_window(r, since, until)]
        s = summarise(name, rows, bad, budget, max(1, a.top))
        s["files"] = [os.path.basename(p) for p in files]
        s["_rows"] = rows
        summaries.append(s)

    report = {"logs_dir": logs_dir, "window": {"since": a.since, "until": a.until},
              "budget_s": budget, "engines": summaries}

    if a.rule:
        return print_rule(report, a.rule, max(1, a.top), a.full)

    if a.json:
        print(json.dumps({**report, "engines": [{k: v for k, v in s.items() if k != "_rows"}
                                                for s in summaries]},
                         indent=2, ensure_ascii=False, default=str))
    else:
        print_text(report, max(1, a.top), a.full)

    if a.csv:
        written = write_csv(report, os.path.abspath(a.csv))
        if written:
            print("CSV written:")
            for p in written:
                print(f"  {p}")
        else:
            print("No CSV written: no requests in this window.")
    if out_path:
        # Said last and said plainly: a person who saw nothing on screen needs to know the
        # report exists and where. Written to the console directly, so it survives even if the
        # tee itself is what failed.
        print()
        print(f"This report was also written to: {out_path}")
        try:
            sys.stdout = _sink.stream if isinstance(sys.stdout, _Tee) else sys.stdout
            _sink.close()
        except Exception:                            # noqa: BLE001
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
