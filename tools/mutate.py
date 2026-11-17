"""Break the code on purpose and check the suite notices.

WHY THIS IS A TOOL AND NOT A HABIT
---------------------------------------------------------------------------------------------
Twice now this package has shipped an assertion that could not fail. r55's `_ELIDED_RE` was
written with doubled backslashes inside a raw string, so the pattern matched nothing and the scan
built on it reported a clean result about work it never did. r59's sweep ran 741 permutations
against a fixture that was refused at an early gate, and reported "0 raised" about code it had
not reached. Both were green. Both were found by hand, late, by someone who happened to wonder.

The only way to know an assertion can fail is to make it fail. That has been done by hand after
each round of this work - edit the file, run the suite, read the output, put the file back - and
a step done by hand after each round is a step that gets skipped on the round where it matters.
So it is a tool, it ships, and it has its own entry in VERIFY.txt.

WHAT A RESULT MEANS
---------------------------------------------------------------------------------------------
Each mutation is a single, surgical edit that SHOULD break something, with the assertions it is
expected to break named beside it. Three outcomes:

    killed        the suite failed, and the failures matched what this mutation claims to break.
    SURVIVED      the suite passed with broken code. Nothing tests this. The tool exits 1.
    wrong target  the suite failed, but not where the mutation says it should. Either the
                  mutation is mis-described or an assertion is coupled to something it should
                  not be. Reported, and the tool exits 1.

A survivor is not a test failure in the ordinary sense - the code is fine. It means the SUITE has
a hole exactly where this mutation sits, which is the thing worth knowing before trusting a
green run.

SAFETY
---------------------------------------------------------------------------------------------
This tool edits source files in place. It hashes every file it touches before it starts and
checks them again at the end, and restores them in a `finally` so an interrupt or a crash inside
the suite cannot leave a mutated tree behind. If a file does not match its original hash when the
tool finishes, that is reported loudly and the tool exits 2 - a mutation tool that corrupts the
package is worse than no mutation tool.

    python tools/mutate.py                 every mutation
    python tools/mutate.py --list          name them without running anything
    python tools/mutate.py -k timing       only the mutations whose name matches
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ORCH = os.path.join("describe", "orchestrator")

# ── the mutations ─────────────────────────────────────────────────────────────────────────────
#
# `kills` is matched case-insensitively against the NAMES of the assertions that failed. A
# mutation must kill at least one assertion matching EACH of its patterns - a mutation that
# claims to break two separate things and breaks one is not described by its claim. Within one
# pattern, `|` separates alternatives: "crash|bug" is answered by either word. The first run of
# this tool reported a correct mutation as "wrong target" because every entry was a conjunction
# and there was no way to say "any of these words will do".
#
# Failures matching none of the patterns are reported as collateral - usually an assertion
# coupled to something it need not be, which is worth knowing rather than a defect.
MUTATIONS: List[Dict[str, Any]] = [
    # ── the timing recorder: every phase, both engines ───────────────────────────────────────
    {
        "name": "timing/display-ground-unwired",
        "why": "the display engine stops counting the plant read it grounds on",
        "file": f"{ORCH}/display_authoring.py",
        "old": '        _cs.spent("ground_s", time.monotonic() - _g0)',
        "new": "        pass",
        "kills": ["ground"],
    },
    {
        "name": "timing/display-model-unwired",
        "why": "the display engine stops counting the model call",
        "file": f"{ORCH}/display_authoring.py",
        "old": '                _cs.spent("model_s", time.monotonic() - _c0)',
        "new": "                pass",
        "kills": ["model"],
    },
    {
        "name": "timing/display-evidence-unwired",
        "why": "the display engine stops counting the duplicate-name check",
        "file": f"{ORCH}/display_authoring.py",
        "old": '            _cs.spent("evidence_s", time.monotonic() - _e0)',
        "new": "            pass",
        "kills": ["evidence"],
    },
    {
        "name": "timing/helper-decorator-removed",
        "why": ("the four helpers timed by decorator stop reporting - the six plant reads that "
                "were counted as `other_s` for six bundles go back to being counted as `other_s`"),
        "file": f"{ORCH}/display_authoring.py",
        "old": "                _cs.spent(phase, time.monotonic() - _t0)",
        "new": "                pass",
        "kills": ["lookup", "suggest"],
    },
    {
        "name": "timing/calc-scope-ground-unwired",
        "why": ("the calc engine goes back to counting only `build_index` as grounding, which is "
                "the defect r60 shipped with and r61 found by listing awaits against phases"),
        "file": f"{ORCH}/calc_authoring.py",
        "old": '        _spent("ground_s", time.monotonic() - _g0)\n    if not g.catalog',
        "new": '        pass\n    if not g.catalog',
        "kills": ["ground"],
    },
    {
        "name": "timing/no-breakdown-on-failures",
        "why": ("answers that did not draft lose their breakdown again - the refusals, the "
                "timeouts and the crashes, which are the expensive ones"),
        "file": f"{ORCH}/display_authoring.py",
        "old": '        if not isinstance(res.get("authoring"), dict):\n            res["authoring"] = {}',
        "new": '        if False:\n            res["authoring"] = {}',
        "kills": ["refus|fail"],
    },
    {
        "name": "timing/calc-no-breakdown-on-failures",
        "why": ("the same on the calc engine. Two engines changed the same way need two "
                "mutations: the display one above passed while this side was untested, which is "
                "how a pair of 'identical' changes comes to be one change and one hope"),
        "file": f"{ORCH}/calc_authoring.py",
        "old": '        if not isinstance(res.get("authoring"), dict):\n            res["authoring"] = {}',
        "new": '        if False:\n            res["authoring"] = {}',
        "kills": ["breakdown"],
    },
    {
        "name": "timing/validate-not-excluded",
        "why": "the display engine claims a validate phase it does not have",
        "file": f"{ORCH}/display_authoring.py",
        "old": '            include=("ground_s", "model_s", "evidence_s", "suggest_s"))',
        "new": "            )",
        "kills": ["validate"],
    },
    {
        "name": "timing/sink-raises",
        "why": ("the recorder stops swallowing its own errors. A measurement that can change what "
                "it measures is worse than no measurement: this is the shape of the bug that "
                "emptied a plant index and reported a working model as unavailable"),
        "file": f"{ORCH}/calc_scope.py",
        "old": ("        sp = SPEND.get()\n        if sp is not None:\n"
                "            sp.add(what, took)\n    except Exception:"),
        "new": ("        sp = SPEND.get()\n        sp.add(what, took)\n"
                "    except SystemExit:"),
        "kills": ["raised|crash|no-op"],
    },
    # ── the report: numbers collected and not shown ──────────────────────────────────────────
    {
        "name": "report/breakdown-not-printed",
        "why": ("the phase medians go back to reaching `--json` and nothing else - computed from "
                "r54, printed nowhere until r62, which is seven bundles of timing work the one "
                "tool that reads it declined to show"),
        "file": "tools/describe-report.py",
        "old": '            print("  spent      " + "  ".join(f"{k[:-2]} {v}" for k, v in phases)',
        "new": '            _ = ("  spent      " + "  ".join(f"{k[:-2]} {v}" for k, v in phases)',
        "kills": ["printed|read"],
    },
    {
        "name": "report/phase-list-hardcoded",
        "why": ("the report goes back to a list of phase names written in the report, which "
                "dropped `suggest_s` silently the moment the engine started recording one"),
        "file": "tools/describe-report.py",
        "old": "        for k, v in sp.items():",
        "new": '        for k, v in [(x, sp.get(x)) for x in ("ground_s", "model_s", "other_s")]:',
        "kills": ["phase"],
    },
    {
        "name": "report/breakdown-sample-size-hidden",
        "why": ("the breakdown stops saying how many requests it is a median of. The first field "
                "run printed a total median LOWER than one of its own parts, because the two "
                "came from different populations and nothing said so"),
        "file": "tools/describe-report.py",
        "old": '                  + f"   (medians over {n_sp} of {s[\'counted\']} request(s), seconds)")',
        "new": '                  + "   (medians, seconds)")',
        "kills": ["median of|sample"],
    },
    {
        "name": "report/no-breakdown-is-silent",
        "why": ("a window with no breakdown in it goes back to printing nothing, which reads as "
                "'this engine has no phases' rather than 'these logs predate the measurement'"),
        "file": "tools/describe-report.py",
        "old": '            print("  spent      no request in this window recorded one "',
        "new": '            _ = ("  spent      no request in this window recorded one "',
        "kills": ["no breakdown"],
    },
    {
        "name": "report/transcript-has-no-bom",
        "why": ("the transcript goes back to BOM-less UTF-8, which Windows PowerShell 5.1 reads "
                "as the ANSI codepage - `Get-Content logs\\describe-report.txt` then shows the "
                "engine's own words as mojibake while the console beside it is correct"),
        "file": "tools/describe-report.py",
        "old": '            _sink = open(out_path, "w", encoding="utf-8-sig")',
        "new": '            _sink = open(out_path, "w", encoding="utf-8")',
        "kills": ["bom|byte order|encoding"],
    },
    {
        "name": "report/no-history-reads-as-a-fault",
        "why": ("a plant that simply has no frame calc is reported as a historian that stopped "
                "recording - the false-absence trap calc_evidence takes two branches to avoid, "
                "reintroduced one layer up in the report"),
        "file": "tools/describe-report.py",
        "old": '            if ev["historian_records_frames"] is False and ev.get("frame_writers") == 0:',
        "new": '            if False:',
        "kills": ["plant's shape"],
    },
    {
        "name": "evidence/writer-count-not-recorded",
        "why": ("the engine stops recording WHY there is no history, so the distinction exists "
                "only in the prose of a note and no tool downstream can tell the two apart"),
        "file": "describe/orchestrator/calc_evidence.py",
        "old": '                    hist["frame_writers"] = writers',
        "new": "                    pass",
        "kills": ["plant's shape|frame"],
    },
    {
        "name": "log/flattener-drops-a-new-field",
        "why": ("the log's fixed key list stops carrying frame_writers, so a field the engine "
                "records reaches nothing downstream - the same defect that lost `suggest_s` one "
                "bundle earlier, and the reason the report's own tests passed on hand-written "
                "dicts while the real pipeline was broken"),
        "file": "describe/orchestrator/calc_describe_log.py",
        "old": '        "frame_writers": hist.get("frame_writers"),',
        "new": "",
        "kills": ["carries the count"],
    },
    {
        "name": "log/rule-notes-not-paired",
        "why": ("the log stops pairing a guard with its own sentence, so a rule with two "
                "branches that mean opposite things records only that it fired - which is how "
                "evidence.no_history came to need grepping twice, wrongly, by hand"),
        "file": "describe/orchestrator/calc_describe_log.py",
        "old": '        "rule_notes": _rule_notes(result.get("notes")),',
        "new": "",
        "kills": ["paired with its own rule|recorded pairing"],
    },
    {
        "name": "report/rule-view-guesses",
        "why": ("the rule view attributes notes to a guard on requests that fired SEVERAL "
                "guards, where the log never recorded which sentence came from which - "
                "inventing an answer rather than saying it is not there"),
        "file": "tools/describe-report.py",
        "old": "        if len(rules) == 1 and len(notes) == 1:",
        "new": "        if notes:",
        "kills": ["attributed by eye|not attributable"],
    },
    # ── guards that have been quietly broken before ──────────────────────────────────────────
    {
        "name": "guards/internal-error-collapses-to-no-draft",
        "why": ("a crash is served as a considered refusal again - 46 bundles of `no_draft` where "
                "the engine was in fact falling over"),
        "file": f"{ORCH}/display_authoring.py",
        "old": '        res = _fail("internal_error", f"drafting failed: {type(e).__name__}: {e}", [],',
        "new": '        res = _fail("no_draft", f"drafting failed: {type(e).__name__}: {e}", [],',
        "kills": ["internal_error|crash|bug"],
    },
    {
        "name": "guards/rule-ids-not-reported",
        "why": "an answer stops saying which guards spoke, so the sweep's coverage report goes blind",
        "file": f"{ORCH}/calc_scope.py",
        "old": "def rules_fired(",
        "new": "def _rules_fired_disabled(",
        "kills": [],          # expected to break a lot; this one is a canary for coupling
        "expect_broad": True,
    },
]


# ── running them ──────────────────────────────────────────────────────────────────────────────

FAIL_RE = re.compile(r"^\s*FAIL\s+(.+?)\s*$")


def sha(path: str) -> str:
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()[:16]


def run_suite(timeout: float) -> Tuple[Optional[int], List[str], str]:
    """(exit code, failing assertion names, the summary line). None code = it did not finish."""
    try:
        p = subprocess.run([sys.executable, "-I", os.path.join("tools", "run-tests.py")],
                           cwd=ROOT, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, [], "the suite did not finish"
    names = [m.group(1) for m in (FAIL_RE.match(l) for l in p.stdout.splitlines()) if m]
    summary = next((l.strip() for l in p.stdout.splitlines() if " passed," in l), "")
    return p.returncode, names, summary


def classify(mut: Dict[str, Any], names: List[str]) -> Tuple[str, List[str], List[str]]:
    """(verdict, matched, collateral)."""
    if not names:
        return "SURVIVED", [], []
    if mut.get("expect_broad"):
        return "killed", names[:3], []
    pats = [[a for a in p.lower().split("|") if a] for p in mut.get("kills") or []]

    def hit(name: str, alts: List[str]) -> bool:
        return any(a in name.lower() for a in alts)

    matched = [n for n in names if any(hit(n, alts) for alts in pats)]
    collateral = [n for n in names if n not in matched]
    # Every pattern must be answered by something, or the mutation is not described by its claim.
    unanswered = ["|".join(alts) for alts in pats if not any(hit(n, alts) for n in names)]
    if unanswered:
        return "wrong target", matched, collateral
    return "killed", matched, collateral


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="break the code on purpose; check the suite notices")
    ap.add_argument("-k", "--match", default="", help="only mutations whose name contains this")
    ap.add_argument("--list", action="store_true", help="name them and stop")
    ap.add_argument("--timeout", type=float, default=600.0, help="seconds per suite run")
    a = ap.parse_args(argv)

    chosen = [m for m in MUTATIONS if a.match.lower() in m["name"].lower()]
    if not chosen:
        print(f"no mutation matches {a.match!r}")
        return 2
    if a.list:
        for m in chosen:
            print(f"  {m['name']:<44} {m['why']}")
        return 0

    # ONE AT A TIME. Two copies of this tool mutating and restoring the same files interleave:
    # one restores a file the other has just mutated, so the suite is run against a tree neither
    # of them intends and the verdicts are quietly wrong. That happened - a run reported three
    # mutations as "wrong target" that are killed cleanly on their own - and it is the one way
    # this tool can corrupt what it is checking, so it refuses rather than warns.
    #
    # NOT in the package tree: held for the whole run, a lock under tools/ tripped the suite's own
    # "no scratch file has been left in the package tree" check on every single mutation, and the
    # collateral buried the result each one was run for. Keyed on the package path, so two
    # checkouts do not block each other.
    import tempfile
    lock = os.path.join(tempfile.gettempdir(),
                        "premhist-mutate-%s.lock" % hashlib.sha256(
                            ROOT.encode("utf-8")).hexdigest()[:12])
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, f"{os.getpid()} {time.strftime('%Y-%m-%d %H:%M:%S')}\n".encode())
        os.close(fd)
    except FileExistsError:
        held = ""
        try:
            held = open(lock, encoding="utf-8").read().strip()
        except Exception:                            # noqa: BLE001
            pass
        print(f"!! another run of this tool holds {lock}")
        print(f"   {held}")
        print("   Wait for it, or delete that file if you are sure nothing is running.")
        return 2

    # Everything we are about to touch, as it stands now.
    files = sorted({m["file"] for m in chosen})
    originals: Dict[str, str] = {}
    before: Dict[str, str] = {}
    for rel in files:
        p = os.path.join(ROOT, rel)
        if not os.path.isfile(p):
            print(f"!! not in this package: {rel}")
            return 2
        originals[rel] = open(p, encoding="utf-8").read()
        before[rel] = sha(p)

    print("=" * 78)
    print(f"{len(chosen)} mutations, against {len(files)} files")
    print("=" * 78)

    survived: List[str] = []
    wrong: List[str] = []
    t0 = time.monotonic()
    try:
        for m in chosen:
            rel, src = m["file"], originals[m["file"]]
            n = src.count(m["old"])
            if n != 1:
                print(f"\n  {m['name']}\n      !! its anchor appears {n} times in {rel}, not once -"
                      f" the mutation is stale and was NOT applied")
                wrong.append(m["name"])
                continue
            p = os.path.join(ROOT, rel)
            open(p, "w", encoding="utf-8").write(src.replace(m["old"], m["new"], 1))
            code, names, summary = run_suite(a.timeout)
            open(p, "w", encoding="utf-8").write(src)          # back at once, before anything else

            if code is None:
                verdict, matched, collateral = "wrong target", [], []
                summary = "the suite did not finish within the timeout"
            else:
                verdict, matched, collateral = classify(m, names)
            mark = {"killed": "killed  ", "SURVIVED": "SURVIVED", "wrong target": "WRONG   "}[verdict]
            print(f"\n  [{mark}] {m['name']}")
            print(f"      {m['why']}")
            print(f"      {summary}")
            for x in matched[:4]:
                print(f"        killed: {x[:88]}")
            if collateral:
                print(f"        also killed {len(collateral)} assertion(s) it does not claim to:")
                for x in collateral[:3]:
                    print(f"          {x[:86]}")
            if verdict == "SURVIVED":
                print("        NOTHING IN THE SUITE NOTICED THIS.")
                survived.append(m["name"])
            elif verdict == "wrong target":
                wrong.append(m["name"])
    finally:
        for rel, src in originals.items():
            open(os.path.join(ROOT, rel), "w", encoding="utf-8").write(src)
        try:
            os.unlink(lock)
        except OSError:
            pass

    # The tree must be exactly as we found it.
    dirty = [rel for rel in files if sha(os.path.join(ROOT, rel)) != before[rel]]

    print()
    print("=" * 78)
    print(f"{len(chosen) - len(survived) - len(wrong)} killed, {len(survived)} survived, "
          f"{len(wrong)} wrong target   ({time.monotonic() - t0:.0f}s)")
    if survived:
        print("\nSURVIVED - the suite has a hole here, and a green run does not cover it:")
        for s in survived:
            print(f"  - {s}")
    if wrong:
        print("\nWRONG TARGET - the mutation is stale, or an assertion is coupled to something "
              "it should not be:")
        for s in wrong:
            print(f"  - {s}")
    if dirty:
        print("\n!! THESE FILES WERE NOT RESTORED - check them before doing anything else:")
        for d in dirty:
            print(f"  - {d}")
        return 2
    print("\nevery file restored to the hash it started with.")
    return 1 if (survived or wrong) else 0


if __name__ == "__main__":
    raise SystemExit(main())
