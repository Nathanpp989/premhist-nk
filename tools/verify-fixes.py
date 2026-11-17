"""verify-fixes.py - check that the patched PremHist QA files are the ones actually installed.

Run it with the bundled Python, from the install folder:

    cd %LOCALAPPDATA%\\PremHist-QA
    python-describe\\python.exe tools\\verify-fixes.py

or point it somewhere else:

    python-describe\\python.exe tools\\verify-fixes.py "C:\\path\\to\\PremHist-QA"

It imports the INSTALLED orchestrator modules and exercises each fix, and text-checks the
PowerShell and seed changes. Read-only: it starts nothing, changes nothing, needs no Ollama and
no running PremHist. Exit code 0 = everything landed, 1 = something did not.
"""
from __future__ import annotations

import os
import sys

ROOT = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
    os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "PremHist-QA")
ROOT = os.path.abspath(ROOT)

PASS, FAIL = [], []
# Checks that match a literal string against source rather than evaluating anything. They are
# the ones that have broken for the wrong reason: six of them pointed at text that had simply
# moved, three separate rounds running, and each time the fix was to repoint the check rather
# than to fix the code - which means they were never testing the code in the first place. They
# still earn their place where there is nothing to call (a constant's value, a pattern's
# presence, an absence), but the summary now prints how much of this file rests on them.
TEXTUAL = []


def check(name, thunk, want):
    """`thunk` is evaluated here, not at the call site, so a half-finished transfer reports every
    missing piece instead of dying on the first AttributeError."""
    try:
        got = thunk() if callable(thunk) else thunk
    except Exception as e:                               # noqa: BLE001
        FAIL.append(name)
        print(f"  [FAIL] {name}\n           raised {type(e).__name__}: {e}")
        return
    if got == want:
        PASS.append(name)
        print(f"  [PASS] {name}")
    else:
        FAIL.append(name)
        print(f"  [FAIL] {name}\n           got  {got!r}\n           want {want!r}")


def _code_only(body):
    """The file with whole-line comments removed.

    An absence check reads the WHOLE file, so it fails on the comment that explains the absence.
    That has now happened twice - once on a string that another test legitimately started using,
    once on a note recording why a pair was removed - and a check that fails for the wrong reason
    is worse than no check. Only lines that are entirely a comment are dropped (Python and
    PowerShell both use #), so a `#` inside a string is untouched."""
    out = []
    for line in body.splitlines():
        t = line.strip()
        if t.startswith("#"):
            continue
        out.append(line)
    return "\n".join(out)


def check_code(name, path, needle, present=True):
    """Like check_text, but blind to commentary. Use it for every ABSENCE check."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            body = _code_only(f.read())
    except OSError as e:
        FAIL.append(name)
        print(f"  [FAIL] {name}: cannot read {path} ({e})")
        return
    TEXTUAL.append(name)
    hit = needle in body
    if hit == present:
        PASS.append(name)
        print(f"  [PASS] {name}")
    else:
        FAIL.append(name)
        print(f"  [FAIL] {name}: {'missing' if present else 'still present'} in "
              f"{os.path.basename(path)}")


def check_text(name, path, needle, present=True):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            body = f.read()
    except OSError as e:
        FAIL.append(name)
        print(f"  [FAIL] {name}: cannot read {path} ({e})")
        return
    TEXTUAL.append(name)
    hit = needle in body
    if hit == present:
        PASS.append(name)
        print(f"  [PASS] {name}")
    else:
        FAIL.append(name)
        print(f"  [FAIL] {name}: {'missing' if present else 'still present'} in {os.path.basename(path)}")


print("=" * 72)
print("PremHist QA - patched-file verification")
print(f"install root : {ROOT}")

# The argument is the install root, but the old message asked for "the folder that CONTAINS
# 'orchestrator'" - which is `describe`, one level in, and passing that got you
# describe\describe\orchestrator and the same message again. Take any of the three.
def _find_describe(root):
    for cand in (os.path.join(root, "describe"),      # the install root (documented)
                 root,                                # someone passed `describe` itself
                 os.path.dirname(root)):              # ...or `describe\orchestrator`
        if cand and os.path.isdir(os.path.join(cand, "orchestrator")):
            return cand
    return None


describe = _find_describe(ROOT) or os.path.join(ROOT, "describe")
orch = os.path.join(describe, "orchestrator")
# Whichever of the three was passed, the package checks further down look in the install root -
# so derive it from the describe folder rather than reporting a Setup.cmd that is one level up.
if os.path.isdir(orch) and os.path.basename(describe).lower() == "describe":
    _root2 = os.path.dirname(describe)
    if _root2 and _root2 != ROOT:
        print(f"install root : {_root2}  (derived from the folder you passed)")
        ROOT = _root2
print(f"describe dir : {describe}  {'(found)' if os.path.isdir(describe) else '(NOT FOUND)'}")
print(f"orchestrator : {orch}  {'(found)' if os.path.isdir(orch) else '(NOT FOUND)'}")
if not os.path.isdir(orch):
    print()
    print("  The orchestrator package is not where this script expected it.")
    print("  Find it with, in PowerShell:")
    print(f'      Get-ChildItem -Recurse -Filter calc_scope.py "{ROOT}" | Select FullName')
    print("  then pass the INSTALL ROOT - the folder that contains 'describe' - as the")
    print("  argument. The folder holding 'orchestrator', or 'orchestrator' itself, also work.")
    sys.exit(1)
sys.path.insert(0, describe)

try:
    from orchestrator import calc_scope as cs
    from orchestrator import calc_authoring as ca
    from orchestrator import display_pipes as dp
    from orchestrator import display_authoring as da
    from orchestrator import llm_runtime as lr
except Exception as e:                                   # noqa: BLE001
    print(f"\n  cannot import the orchestrator modules: {type(e).__name__}: {e}")
    sys.exit(1)
print()

print("Round 1 - the three Describe fixes")
check("stem('status') is 'status', not 'statu'", lambda: cs.stem("status"), "status")
check("a 'status' request matches a Run State attribute",
      lambda: cs._attr_strength("Run State", "the pump status yesterday") > 0, True)
check("a quoted label no longer picks the line type",
      lambda: dp.parse_connects("connect Pump P-501 to Tank T-301 labeled 'Main steam'")[0]["line"],
      "process")
check("an explicit steam line still works",
      lambda: dp.parse_connects("run a steam line from the boiler to the deaerator")[0]["line"], "steam")
check("3-sigma / 15 minutes no longer license chart limits",
      lambda: sorted(ca._numbers_in("control chart on Bearing Temp, 3-sigma, every 15 minutes, center 50")),
      [50.0])
check("limits the request really states are kept",
      lambda: sorted(ca._numbers_in("center 50, limits 44 to 56")), [44.0, 50.0, 56.0])

print()
print("Round 2 - budgets, truncation, retry cost")
check("llm_runtime exports the retry cost", lambda: hasattr(lr, "max_call_seconds"), True)
check("one round's worst case at a 120 s timeout", lambda: lr.max_call_seconds(120), 162)
check("display Describe has a time budget", lambda: hasattr(da, "TOTAL_BUDGET_S"), True)
check("calc Describe subtracts the round ceiling", lambda: hasattr(ca, "_round_ceiling_s"), True)

idx = cs.PlantIndex()
idx.truncated = True
check("a truncated index makes no absence claim",
      lambda: cs.plant_refusal(idx, "the bearing temperature of the compressors"), None)
check("the not-a-calc refusal still fires on a truncated index",
      lambda: (cs.plant_refusal(idx, "email me the daily total") or {}).get("topic"), "a message")

print()
print("Round 4 - rollup paths and bare numbers")
check("a rollup path reduces to the attribute", lambda: ca._norm_ref("c|'Bearing Temp'"), "Bearing Temp")
check("...and so does any other prefix", lambda: ca._norm_ref("p|'Bearing Temp'"), "Bearing Temp")
check("a bare number is not an element identity", lambda: cs._distinct_tokens("Unit 1 Boiler"), [])
check("a real tag still is", lambda: cs._distinct_tokens("Pump P-503"), ["P-503"])
check("draft_display has the never-raises wrapper", lambda: hasattr(da, "_draft_display"), True)

print()
print("Round 5 - the medium words")
t = cs.Template({"id": 1, "name": "Storage Tank", "attributes": [{"name": "Level", "kind": "tag"}]})
e = cs.Element({"id": 10, "name": "Tank T-301", "path": "/Tank Farm/Tank T-301", "parent": None,
                "template": 1, "template_name": "Storage Tank",
                "attributes": [{"name": "Level", "units": "%",
                                "value": {"kind": "tag",
                                          "tag": {"dataset": "PremPlantUA",
                                                  "name": "SIM-LI-301.PV", "eng_units": "%",
                                                  "point_type": "numeric"}}}]})
t.elements = [10]
idx2 = cs.PlantIndex()
idx2.templates = [t]
idx2.elements = {10: e}
idx2.points = [{"name": "SIM-LI-301.PV", "description": "tank level"}]
check("'water level' is not refused on a plant with levels",
      lambda: cs.plant_refusal(idx2, "the average water level in each tank"), None)
check("'oil temperature' is not refused either",
      lambda: cs.plant_refusal(idx2, "the oil temperature in each tank"), None)
check("a genuinely absent subject is still refused",
      lambda: (cs.plant_refusal(idx2, "the steam flow") or {}).get("topic"), "steam")

print()
print("Round 6 - the Describe service reports its own engines")
_app = None
for cand in (os.path.join(describe, "describe_app.py"),
             os.path.join(os.path.dirname(orch), "describe_app.py")):
    if os.path.isfile(cand):
        _app = cand
        break
if _app:
    check_text("describe_app reports engine imports", _app, "_engine_state")
    check_text("...and ok reflects them", _app, "all(v is True for v in engines.values())")
else:
    FAIL.append("describe_app.py found")
    print("  [FAIL] describe_app.py found: not beside the orchestrator package")

print()
print("Round 7 - the plant index cache and the one glyph catalog")
check("build_index has a TTL cache", lambda: hasattr(cs, "index_cache_stats"), True)
check("...with a documented default", lambda: cs.INDEX_TTL_S, 60.0)
check("...that can be turned off", lambda: callable(cs.invalidate_index_cache), True)
check("PORTLESS_GLYPHS lives in the catalog",
      lambda: __import__("orchestrator.display_glyphs", fromlist=["x"]).PORTLESS_GLYPHS
      is dp.PORTLESS_GLYPHS, True)
check("the catalog still holds 90 glyphs",
      lambda: len(__import__("orchestrator.display_glyphs", fromlist=["x"]).GLYPHS), 90)
check("grounding preview on both engines",
      lambda: hasattr(ca, "preview_grounding") and hasattr(da, "preview_grounding"), True)
_rc = os.path.join(describe, "routes_common.py")
check_text("routes share one error envelope", _rc, "def envelope")
check_text("...and carry a request id", _rc, "new_request_id")

print()
print("Round 8 - the display outcome log, one failure shape, the catalog audit")
check("display Describe has an outcome log",
      lambda: __import__("orchestrator.display_describe_log", fromlist=["x"]).DEFAULT_PATH.endswith(
          "display_describe_log.jsonl"), True)
check("...with the same outcome vocabulary as calcs",
      lambda: sorted({__import__("orchestrator.display_describe_log", fromlist=["x"]).outcome_of(r, f)
                      for r, f in (({"ok": True, "authoring": {"model_calls": 1}}, False),
                                   ({"ok": True, "authoring": {"model_calls": 1}}, True),
                                   ({"ok": True, "authoring": {"model_calls": 0}}, False),
                                   ({"ok": False, "code": "no_draft"}, False),
                                   ({"ok": False, "code": "bad_request"}, False),
                                   ({"ok": False, "code": "llm_unavailable"}, False))}),
      ["bad_request", "draft", "edit", "error", "no_change", "refusal"])
check("...and it is written by the engine, for every answer",
      lambda: "_dlog.record" in __import__("inspect").getsource(da.draft_display), True)

# One failure shape across both engines: the viewer needs one renderer, not two.
_SHAPE = ("ok", "code", "error", "notes", "reason", "missing", "suggestions")
_cf = lambda: ca._fail("no_draft", "x")                       # noqa: E731
_df = lambda: da._fail("no_draft", "x", [])                   # noqa: E731
check("a display failure carries reason / missing / suggestions",
      lambda: [k for k in _SHAPE if k not in _df()], [])
check("...the same keys a calc failure carries",
      lambda: [k for k in _SHAPE if k not in _cf()], [])
check("...and missing / suggestions are lists on both",
      lambda: all(isinstance(f()[k], list) for f in (_cf, _df) for k in ("missing", "suggestions")),
      True)
check("display suggestions invent nothing when there is no grounding",
      lambda: da._suggest(None), [])

# The glyph catalog's own audit, run here so catalog drift fails verification rather than
# surfacing later as an AttributeError in the middle of a Describe.
def _audit():
    import importlib.util
    p = os.path.join(ROOT, "tools", "gen_glyph_catalog.py")
    if not os.path.isfile(p):
        return ["tools/gen_glyph_catalog.py is not installed"]
    spec = importlib.util.spec_from_file_location("_gen_glyph_catalog", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)                              # type: ignore[union-attr]
    return mod.audit()


check("the glyph catalog audits clean", _audit, [])

print()
print("Round 9 - the outcome logs are bounded, and a bad request is not an error")
_cdl = __import__("orchestrator.calc_describe_log", fromlist=["x"])
_ddl = __import__("orchestrator.display_describe_log", fromlist=["x"])
check("an empty request is not logged as an engine error",
      lambda: _cdl.outcome_of({"ok": False, "code": "bad_request"}), "bad_request")
check("...and a dead model still is",
      lambda: _cdl.outcome_of({"ok": False, "code": "llm_unavailable"}), "error")
check("...and both engines agree on it",
      lambda: _cdl.outcome_of({"ok": False, "code": "bad_request"})
      == _ddl.outcome_of({"ok": False, "code": "bad_request"}), True)
check("the shared log writer is installed",
      lambda: __import__("orchestrator.describe_log_io", fromlist=["x"]).max_bytes() > 0, True)
check("a 200k-char calc body is capped on the line",
      lambda: len(_cdl.entry("q", None, {"ok": True, "intent": "i",
                                         "document": {"body": "x" * 200_000}}, 1.0)["body"]) < 21_000, True)
check("notes are capped on both logs",
      lambda: all(len(e["notes"]) <= 21 for e in (
          _cdl.entry("q", None, {"ok": True, "notes": ["n" * 9_000] * 50}, 1.0),
          _ddl.entry("q", {}, {"ok": True, "display": {"symbols": []}, "notes": ["n" * 9_000] * 50,
                               "authoring": {"model_calls": 1}}, 1.0))), True)
# A cap must bound a field, never re-type it: `choices` and `scope_proposal` are read as objects
# by anything that reads the calc log, and an earlier version of the cap turned them into JSON
# strings. Caught by running the original and the patched log side by side.
check("capping keeps a small object an object",
      lambda: type(_cdl.entry("q", None, {"ok": False, "code": "scope_proposal",
                                          "scope_proposal": {"why": "w"}}, 1.0)["scope_proposal"]).__name__,
      "dict")
check("...and a small choice list a list of objects",
      lambda: _cdl.entry("q", None, {"ok": False, "code": "choose_scope",
                                     "choices": [{"a": 1}]}, 1.0)["choices"], [{"a": 1}])
check("...while an oversized one is still capped",
      lambda: isinstance(_cdl.entry("q", None, {"ok": False, "code": "scope_proposal",
                                                "scope_proposal": {"why": "w" * 90000}},
                                    1.0)["scope_proposal"], str), True)
check("no line can exceed the backstop",
      lambda: len(__import__("orchestrator.describe_log_io", fromlist=["x"]).line_of(
          {"ts": "t", "outcome": "draft", "body": "y" * 300_000, "mystery": "z" * 300_000}).encode())
      <= __import__("orchestrator.describe_log_io", fromlist=["x"]).MAX_LINE_BYTES, True)

print()
print("Round 10 - the Describe outcome report")


def _report_mod():
    import importlib.util
    p = os.path.join(ROOT, "tools", "describe-report.py")
    spec = importlib.util.spec_from_file_location("_describe_report", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)                              # type: ignore[union-attr]
    return mod


check("tools/describe-report.py ships",
      lambda: os.path.isfile(os.path.join(ROOT, "tools", "describe-report.py")), True)
check("...and its .cmd wrapper",
      lambda: os.path.isfile(os.path.join(ROOT, "tools", "describe-report.cmd")), True)
check("it reads rotated generations oldest first",
      lambda: [os.path.basename(p) for p in _report_mod().generations(
          os.path.join(ROOT, "logs"), "calc_describe_log.jsonl")]
      in ([], ["calc_describe_log.jsonl"], ["calc_describe_log.prev.jsonl"],
          ["calc_describe_log.prev.jsonl", "calc_describe_log.jsonl"]), True)
check("a malformed entry is never counted as an outcome",
      lambda: _report_mod().summarise("t", [{"ts": "2026-01-01T00:00:00Z"}, {"outcome": "draft"}],
                                      0, 150.0, 5)["outcomes"], {"draft": 1})
check("...and is reported instead",
      lambda: _report_mod().summarise("t", [{"ts": "2026-01-01T00:00:00Z"}], 0, 150.0, 5
                                      )["malformed_entries"], 1)
check("a missing timestamp cannot become the window start",
      lambda: _report_mod().summarise("t", [{"outcome": "draft"},
                                            {"ts": "2026-05-05T00:00:00Z", "outcome": "draft"}],
                                      0, 150.0, 5)["first"], "2026-05-05T00:00:00Z")
check("over-budget requests are counted",
      lambda: _report_mod().summarise("t", [{"ts": "t", "outcome": "draft", "seconds": 200.0},
                                            {"ts": "t", "outcome": "draft", "seconds": 10.0}],
                                      0, 150.0, 5)["seconds"]["over_budget"], 1)
check("the budget comes from the engine, not a constant",
      lambda: _report_mod().engine_budget(), da.TOTAL_BUDGET_S)

print()
print("Round 11 - the selftest route, and what /health now reports")
_st = os.path.join(describe, "routes_selftest.py")
_ap_py = os.path.join(describe, "describe_app.py")
check_text("routes_selftest.py ships", _st, "api/describe/selftest")
check_text("...and makes no model call", _st, '"model_call_made": False')
check_text("...and checks the model is actually pulled", _st, "model_pulled")
check_text("...and reads sites() as {sites: [...]}, not as a site", _st, '(sites or {}).get("sites")')
check_text("the app mounts selftest defensively", _ap_py, "import routes_selftest")
check_text("...so a missing selftest cannot stop the service", _ap_py, '_SELFTEST = f"')
check_text("/health reports the version and uptime", _ap_py, '"uptime_s"')
check_text("/health reports the plant index cache", _ap_py, "def _index_state")
check_text("the index is warmed at startup", _ap_py, "async def _warm")
check_text("...only where it is told to look", _ap_py, 'WARM_URL_ENV = "PREMALYTICS_PREMHIST_URL"')
check_text("...and an unreachable PremHist is not reported as an empty plant",
           _ap_py, '"state": "unreachable"')
check_text("qa-common configures the warm", os.path.join(ROOT, "qa-common.ps1"),
           "PREMALYTICS_PREMHIST_URL")
check_text("diagnose calls the selftest route",
           os.path.join(ROOT, "tools", "diagnose-describe.ps1"), "/api/describe/selftest")
check_code("...and no longer claims /health skips the engines",
           os.path.join(ROOT, "tools", "diagnose-describe.ps1"),
           "It does NOT check", present=False)
check_text("README documents the selftest", os.path.join(ROOT, "README-QA.md"),
           "/api/describe/selftest")

print()
print("Round 13 - the index follows the plant, images are visible, embeddings are called")
_ps = os.path.join(orch, "premhist_rest.py")
check_text("the client can read the catalog version", _ps, "def catalog")
check_text("the index cache keys on it", os.path.join(orch, "calc_scope.py"), "catalog_version")
check_text("...reading it ONCE, before any build", os.path.join(orch, "calc_scope.py"),
           "version = await _catalog_version(ground)")
check("...and the stats say what it is keyed on",
      lambda: "keyed_on" in cs.index_cache_stats(), True)
check("a ground without catalog() still falls back to the TTL",
      lambda: __import__("asyncio").new_event_loop().run_until_complete(
          cs._catalog_version(object())), None)

check("the display grounding can carry image names",
      lambda: hasattr(cs, "__name__") and "images" in da._Grounding().__dict__, True)
check_text("...and the prompt lists them", os.path.join(orch, "display_authoring.py"),
           "IMAGE LIBRARY")
check_text("...only when the request asks for one", os.path.join(orch, "display_authoring.py"),
           "_IMAGE_WANTED_RE")
check("...bounded so a big library cannot crowd the prompt",
      lambda: da.MAX_IMAGE_NAMES <= 100, True)

_sem = __import__("orchestrator.semantic_grounding", fromlist=["x"])
check("the embedding path is finally called", lambda: callable(_sem.rank), True)
check("...off unless switched on",
      lambda: (os.environ.pop(_sem.ENABLED_ENV, None), _sem.enabled())[1], False)
check("...and cosine is sane on a zero vector", lambda: _sem.cosine([0, 0], [1, 2]), 0.0)
check("...and it only ever improves a refusal, never the grounding",
      lambda: "suggestions" in __import__("inspect").getsource(da._suggest_semantic), True)
# The MCP adapter is optional: a Describe-only install has no mcp\ folder, and reporting that
# as five failures would be noise rather than a finding. ph_mcp_server.py is PremHist's own file,
# edited in place by apply-patch.ps1 rather than shipped, so it is only checked when it is there.
_mcp = os.path.join(ROOT, "mcp", "ph_mcp_describe.py")
_mcp_server = os.path.join(ROOT, "mcp", "ph_mcp_server.py")
if os.path.isfile(_mcp):
    check_text("the MCP adapter has the Describe tools", _mcp, "async def describe_selftest")
    check_text("...registered the way the others are", _mcp, "def register(mcp")
    check_text("...and finding the engines beside it", _mcp, "PREMALYTICS_DESCRIBE_DIR")
    if os.path.isfile(_mcp_server):
        check_text("ph_mcp_server registers them", _mcp_server, "ph_mcp_describe.register(mcp")
        check_text("...guarded, so the adapter still starts without them", _mcp_server,
                   "describe tools not registered")
    else:
        print("  [skip] mcp\\ph_mcp_server.py is not in this install, so nothing registers them")
else:
    print("  [skip] mcp\\ph_mcp_describe.py is not installed (no MCP adapter here)")
_apply = os.path.join(ROOT, "tools", "apply-patch.ps1")
if os.path.isfile(_apply):
    check_text("apply-patch copies mcp\\ too", _apply, 'Get-ChildItem (Join-Path $src "mcp")')
    check_text("...and edits the server in place rather than replacing it", _apply,
               "function Add-QaDescribeToMcp")
check("the behaviour suite ships",
      lambda: os.path.isfile(os.path.join(ROOT, "tools", "run-tests.py")), True)

def _dry_refused() -> bool:
    """With ORCH_CALC_DRY_RUN unset, the client must REFUSE its own dry run: read-only by
    default is enforced in the transport, not just left uncalled. Nothing is sent - the guard
    raises before a socket is opened, so this needs no PremHist."""
    pr = __import__("orchestrator.premhist_rest", fromlist=["x"])
    os.environ.pop(pr.DRY_RUN_ENV, None)
    try:
        pr.PremhistRest("http://127.0.0.1:65000", "verify").dry_run_calc({"name": "x"})
        return False
    except pr.PremhistError as e:
        return e.code == "refused"
    except Exception:
        return False


print()
print("Round 14 - the asset model gets peer relations, and a draft gets checked against data")
_al = __import__("orchestrator.asset_links", fromlist=["x"])
_ce = __import__("orchestrator.calc_evidence", fromlist=["x"])
_cspath = os.path.join(orch, "calc_scope.py")

check("asset_links ships", lambda: callable(_al.build), True)
check("an attribute name that points at another asset is recognised",
      lambda: _al.relation_of("Discharges To"), (_al.FEEDS, False))
check("...and one read backwards is stored as the same edge",
      lambda: _al.relation_of("Fed By"), (_al.FEEDS, True))
check("...while an ordinary attribute is not a relation",
      lambda: _al.relation_of("Setpoint"), None)
check_text("the static value the index used to drop is kept", _cspath, "def _static_text")
check_text("...and only for an attribute that is not tag-bound", _cspath,
           '"value": None if tag else _static_text')
check_text("the index carries the topology", _cspath, "idx.links = await _build_links(idx)")
check("...and both engines ground through one helper",
      lambda: callable(cs.link_lines) and callable(cs.links_summary), True)
check("a plant with no topology gets no CONNECTIONS block",
      lambda: cs.link_lines(None), [])
check_text("the calc prompt shows it", os.path.join(orch, "calc_authoring.py"), "g.link_lines")
check_text("the display prompt shows it", os.path.join(orch, "display_authoring.py"),
           "async def _ground_links")
check_text("...derived from elements already read, not a second index build",
           os.path.join(orch, "display_authoring.py"), "_cs.Element(e)")
check_text("a drafted pipe is checked against the plant", os.path.join(orch, "display_authoring.py"),
           "def _note_unmodelled_pipes")
check_text("...and says nothing when an asset has no connections modelled at all",
           os.path.join(orch, "display_authoring.py"), "graph.touching(ia)")
check("a declared topology can be pointed at by env",
      lambda: _al.LINKS_ENV, "ORCH_ASSET_LINKS")
check("...and a mis-typed path is reported, not silently ignored",
      lambda: bool(_al.declared_path.__doc__ and "WHETHER OR NOT it exists" in _al.declared_path.__doc__),
      True)
check("the topology is bounded", lambda: _al.MAX_LINKS <= 5000 and _al.MAX_DEPTH <= 10, True)

check("calc_evidence ships", lambda: callable(_ce.gather), True)
check_text("frames() is finally called", os.path.join(orch, "calc_evidence.py"), 'getattr(ground, "frames"')
check("the client can list calcs, for the duplicate check",
      lambda: callable(getattr(__import__("orchestrator.premhist_rest", fromlist=["x"]).PremhistRest,
                               "calcs", None)), True)
check("...with a limit, so page one is not mistaken for the plant",
      lambda: "limit" in __import__("inspect").getsource(
          __import__("orchestrator.premhist_rest", fromlist=["x"]).PremhistRest.calcs), True)
check("a draft is never reported as its own duplicate",
      lambda: _ce.find_duplicates([{"id": 7, "name": "X"}], name="X", outputs=[], scope=None,
                                  self_id=7), [])
check("...which covers a display being described into, not only a calc",
      lambda: len(_ce.find_duplicates([{"id": 7, "name": "X"}], name="X", outputs=[], scope=None,
                                      self_id=None, kind="display")), 1)
check("the dry run is off unless switched on",
      lambda: (os.environ.pop(_ce.DRY_RUN_ENV, None), _ce.dry_run_enabled())[1], False)
check("...and the client itself refuses it while it is off", lambda: _dry_refused(), True)
check("...so one env name governs both",
      lambda: _ce.DRY_RUN_ENV == __import__("orchestrator.premhist_rest",
                                            fromlist=["x"]).DRY_RUN_ENV, True)
check("the evidence pass is bounded in calls and in seconds",
      lambda: _ce.MAX_CALLS <= 12 and _ce.DEFAULT_BUDGET_S <= 15, True)
check_text("a draft carries its evidence", os.path.join(orch, "calc_authoring.py"),
           '"evidence": evidence')
check_text("...and it can never cost the draft", os.path.join(orch, "calc_authoring.py"),
           "async def _evidence")
check_text("/health says whether both are on", os.path.join(ROOT, "describe", "describe_app.py"),
           "def _features_state")
check_text("the selftest reports the topology", os.path.join(ROOT, "describe", "routes_selftest.py"),
           'steps["connections"]')
check_text("...and the data check", os.path.join(ROOT, "describe", "routes_selftest.py"),
           'steps["evidence"]')
check_text("...and says when it could NOT read the topology, rather than reporting none",
           os.path.join(ROOT, "describe", "routes_selftest.py"), '"skipped"')
check_text("...and still makes no model call", os.path.join(ROOT, "describe", "routes_selftest.py"),
           '"model_call_made": False')

print()
print("Round 15 - the walks get callers, the prompt gets state names, the caps come off")
_da = __import__("orchestrator.display_authoring", fromlist=["x"])
_ca = __import__("orchestrator.calc_authoring", fromlist=["x"])
_th = __import__("orchestrator.thresholds", fromlist=["x"])
_cl = __import__("orchestrator.calc_describe_log", fromlist=["x"])
_pr = __import__("orchestrator.premhist_rest", fromlist=["x"])

check("a request's direction is read", lambda: sorted(_al.direction_of("what feeds Tank 2")), ["up"])
check("...and an equipment noun is not a topology question",
      lambda: _al.direction_of("the header pressure"), set())
check("the walks finally have a caller", lambda: _al.expand_focus.__module__.endswith("asset_links"), True)
check_text("...from the calc engine", os.path.join(orch, "calc_authoring.py"), "_cs.link_focus(")
check_text("...and from the display engine", os.path.join(orch, "display_authoring.py"),
           "async def _add_connected")
check("a request that asks nothing widens nothing",
      lambda: _al.expand_focus(None, [1], "the average level"), [1])

check("a digital tag's codes reach the calc prompt",
      lambda: _ca._states_of({"states": {"2": "Running"}}), "  states: 2=Running")
check("...and an analogue tag gets none", lambda: _ca._states_of({}), "")
check_text("...joined from the point list, which is where states live",
           os.path.join(orch, "calc_authoring.py"), "def _attach_states")

check("evidence is countable, not only prose",
      lambda: _cl.evidence_summary({"checked": ["duplicates"],
                                    "duplicates": [{"name": "X"}]})["duplicates"], 1)
check("...and an absent check is not a clean one",
      lambda: _cl.evidence_summary({}), None)
check_text("the report adds it up", os.path.join(ROOT, "tools", "describe-report.py"),
           "def evidence_totals")
check_text("...and the display log carries the same shape",
           os.path.join(orch, "display_describe_log.py"), '"evidence"')

check("the client can list displays",
      lambda: callable(getattr(_pr.PremhistRest, "displays", None)), True)
check("...including archived ones, which still collide on name",
      lambda: "archived" in __import__("inspect").getsource(_pr.PremhistRest.displays), True)
check("a display gets the same duplicate check",
      lambda: callable(getattr(_ce, "gather_display", None)), True)
check_text("...wired into draft_display", os.path.join(orch, "display_authoring.py"),
           "async def _display_evidence")
check("the batch point read exists",
      lambda: callable(getattr(_pr.PremhistRest, "resolve_points", None)), True)
check("...and is allowed without the dry-run switch, because it creates nothing",
      lambda: ("POST", "/api/v1/points/resolve") in _pr._WRITE_FREE_POSTS, True)

check("the index cap is no longer 300", lambda: cs.index_max_elements() >= 2000, True)
check("the display element cap is no longer 40", lambda: _da.max_elements() >= 80, True)
check("...and both are settable", lambda: (cs.INDEX_MAX_ENV, _da.ELEMENTS_ENV),
      ("ORCH_PLANT_INDEX_MAX", "ORCH_DISPLAY_MAX_ELEMENTS"))
check_text("the element reads run in parallel, which is what makes the cap usable",
           os.path.join(orch, "calc_scope.py"), "async def _read_elements")
check_text("...bounded, not an unbounded fan-out", os.path.join(orch, "calc_scope.py"),
           "width = max(1, index_readers())")
check("a bad setting falls back rather than crashing",
      lambda: cs.int_env("ORCH_NOT_A_REAL_SETTING", 11), 11)
check("the differential harness ships",
      lambda: os.path.isfile(os.path.join(ROOT, "tools", "diff-test.py")), True)
check_text("...and finds its reference in apply-patch's own backups",
           os.path.join(ROOT, "tools", "diff-test.py"), "def candidates")
check_text("...rewriting the package name, so the original cannot import the patched modules",
           os.path.join(ROOT, "tools", "diff-test.py"), "class _RefLoader")
check_text("...and never writes into the backup it is reading",
           os.path.join(ROOT, "tools", "diff-test.py"), "def set_data")
check("the behaviour suite covers llm_runtime and settings",
      lambda: all(p in open(os.path.join(ROOT, "tools", "run-tests.py"), encoding="utf-8").read()
                  for p in ("part_runtime", "llm_runtime", "settings")), True)

print()
print("Round 16 - the deep sweep derives its own fixture instead of trusting a hardcoded one")
# A fuzz harness whose happy path is hardcoded reports safety it never tested: the first version
# of part_deep ran 741 permutations that were all refused at the same gate, because the model's
# `needs` use `attribute` and the fixture said `name`. These checks are about the FINDER, not the
# values it finds - pinning the values here would put the brittleness straight back.
_RT = os.path.join(ROOT, "tools", "run-tests.py")
_dis_py = os.path.join(orch, "display_authoring.py")
_cs_py = os.path.join(orch, "calc_scope.py")
check_text("the deep sweep finds its baseline rather than assuming it", _RT, "async def find_baseline")
check_text("...starting from the naive guess, so the search has to do work", _RT,
           "START = {k: v[0] for k, v in CAND.items()}")
check_text("...reading the refusal to pick the next move", _RT, "def hint(")
check_text("...with greedy coordinate ascent under it for whatever no rule covers", _RT,
           "greedy phase")
check_text("...scored by how far down the pipeline it got, not by pass/fail", _RT, "def depth(")
check_text("...measured from an observed validate call, not a claimed one", _RT,
           'g.calls.get("validate")')
check_text("...then walking to the richest shape that still drafts", _RT,
           'for dim, rich in (("body", "let_output")')
check_text("...and the fixture the sweep fuzzes IS what the finder settled on", _RT,
           "CALC_REPLY = calc_reply_of(WIN)")
check_text("...the scope too, so the sweep cannot draft against an unpinned one", _RT,
           "CTX = WIN[\"ctx\"]")
check_text("...and it fails loudly when nothing drafts at all", _RT,
           "NO clean baseline")
check_code("the old hardcoded calc fixture is gone", _RT,
           '"needs": [{"quantity": "temperature", "attribute": "Bearing Temp"}]', present=False)
# This was a whole-file absence check for `context={"scope": ...}`, which broke the moment
# another part pinned a scope in its own helper - a check that fails for the wrong reason is
# worse than no check. What matters is that the DEEP sweep's helper takes the discovered scope.
check_text("...and the sweep's own helper drafts against the discovered scope", _RT,
           "model=\"f\", context=CTX)")
check_text("verify-fixes takes the install root, the describe folder or orchestrator itself",
           os.path.join(ROOT, "tools", "verify-fixes.py"), "def _find_describe")

print()
print("Round 17 - a reference that is not specific, and a number that is not the person's")
_ca_py = os.path.join(orch, "calc_authoring.py")
# 1. An identifying tag that several assets carry. plan_scope step 1 handled exactly one match
# and had no branch for more, so "the flow deviation of PS-100" on two mirrored trains came back
# as a proposal for "each Pump Station (2 stations)" - a specific question answered with a
# plant-wide calc, and nothing said about the collision.
check_text("a name several assets carry is a question, not a silent widening", _cs_py,
           "if len(els) > 1:")
check_text("...asked about the assets themselves", _cs_py, '_choice(idx, {"element": e.id}, why)')
check_text("...naming the token that collided", _cs_py, "def collided_token")
check_text("...bounded, with a note when there are more", _cs_py, "MAX_NAME_CHOICES")
check_text("...and the note reaches the answer", _ca_py, 'getattr(plan, "note", None)')
# 2. The dimension guard derived the kind correctly and then enforced only five of them.
check("the dimension guard checks every kind it derives, not five",
      lambda: (len(_ca._CHECKED_KINDS) > 5,
               _ca._unit_class("A") not in _ca._kind_classes("power"),
               sorted({k for k, _r in _ca._CLASS_WORDS} | {k for k, _r in _ca._UNIT_CLASSES})
               == sorted(set(_ca._CHECKED_KINDS) | {"length", "mass", "volume"})),
      (True, True, True))
check_text("...with the crossings named rather than exempted wholesale", _ca_py, "_ALLOW_KINDS")
check_text("...so temperature is enforced too", _ca_py, '"temperature", "volflow"')
check("...and the old blanket exemption is gone",
      lambda: "strict = {" not in open(_ca_py, encoding="utf-8").read(), True)
# 3. A threshold in the BODY. The chart guard inspects chart.limits, and the prompt rule is
# written for the SQC limits object, so a number invented from "hot" was shipped by both.
check_text("a threshold in the body is guarded as well as one in the chart", _ca_py,
           "def _threshold_guard")
check_text("...reading only comparison operands, not every number in the body", _ca_py,
           "_CMP_NUM_RE")
check_text("...against every number the request writes, cue or no cue", _ca_py,
           "def _all_numbers_in")
check_text("...and it asks rather than inventing one", _ca_py,
           "would be my \"\n                              f\"judgement about this plant")
check("below freezing is a constant, not a judgement",
      lambda: (sorted(_th.objective_numbers("below freezing", "degC", "temperature")),
               sorted(_th.objective_numbers("below freezing", "degF", "temperature"))),
      ([0.0], [32.0]))
check("...in the units of the tag it is compared against",
      lambda: _th.objective_numbers("below freezing", "m3/h", "volflow") == set(), True)
check("...and no other magnitude word is treated as objective",
      lambda: [w for w in ("hot", "warm", "cold", "high", "low", "normal")
               if _th.objective_numbers(f"when it is {w}", "degC", "temperature")], [])
# 4. The differential harness spoke for modules it had not compared.
_dt = os.path.join(ROOT, "tools", "diff-test.py")
check_text("the differential harness picks a reference that can be loaded", _dt,
           "supports {scores[best_i]} references")
check_text("...and its verdict speaks only for what it compared", _dt,
           "No regression IN WHAT WAS COMPARED")
check_text("...and says so when a pre-patch reference differs nowhere", _dt,
           "is probably not the code this package patched")
check("the behaviour suite covers both", 
      lambda: all(x in open(os.path.join(ROOT, "tools", "run-tests.py"), encoding="utf-8").read()
                  for x in ("part_ambiguity", "part_thresholds")), True)


print()
print("Round 18 - the kinds the guard can derive at all")
# r26 made the guard enforce every kind it derived, which showed how few it derived: level,
# speed, vibration, ph, conductivity, torque, frequency and density all came back empty, so a
# need named only that way was unenforced however it was mapped.
check("the kind vocabulary covers the pH scale",
      lambda: ("ph" in _ca._kind_classes("the pH of the outlet"), _ca._unit_class("pH")),
      (True, "ph"))
check_text("...conductivity, torque, frequency and density", _ca_py, '("density", r"\\bdensit')
check_text("...and rotational speed", _ca_py, '("rotspeed", r"\\brpm\\b')
check_text("a level is read four ways, so all four are accepted", _ca_py,
           '("pressure", r"\\blevel\\b")')
check_text("...and a vibration likewise", _ca_py, '("accel", r"\\bvibration\\b')
check_text("the new unit patterns are appended, so nothing reclassifies", _ca_py,
           "Appended deliberately: first match wins")
check_text("...and the guard enforces the new kinds", _ca_py, '"density", "speed", "accel"')
check("length, volume and mass are deliberately left unenforced",
      lambda: 'enforcing them would' in open(_ca_py, encoding="utf-8").read(), True)
check_text("neutral is 7 by the definition of the scale, not by local judgement", _ca_py,
           "_PH_ANCHOR_RE")
# Checked on the VALUE, not the file text: the comment that explains the removal names the pair,
# so a whole-file absence check fails on the very note that documents it. Second time a blunt
# text check has done this, after the Round 16 one.
check("...and the crossing that was never earned is gone",
      lambda: ("percent", "volflow") not in ca._ALLOW_KINDS, True)
check("...while the one with a reason behind it stays",
      lambda: ("volflow", "percent") in ca._ALLOW_KINDS, True)
check_text("...with the reason it was removed recorded", _ca_py,
           "was never earned")
check("the behaviour suite covers the vocabulary",
      lambda: "part_dimensions" in open(os.path.join(ROOT, "tools", "run-tests.py"),
                                        encoding="utf-8").read(), True)


print()
print("Round 19 - what this plant reads it in, a band nobody set, and a folder that is not the bundle")
_th_py = os.path.join(orch, "thresholds.py")
# 1. Per-site unit expectations. r27 left length / volume / mass unenforced because "head" is
# metres on one site and kPa on the next, and said nothing at all about a word the vocabulary
# had never heard of. The plant's own attributes carry the answer, and they are already grounded.
check("thresholds.py ships", lambda: os.path.isfile(_th_py), True)
check_text("the plant's own convention is read from attributes already grounded", _ca_py,
           "def _site_units")
check_text("...matched on the package's stems, so 'flow rate' misses 'Rated Power'", _th_py,
           "_cs.stems(str(quantity")
check_text("...keeping the raw unit too, for a quantity nothing classifies", _th_py,
           "NTU has no class")

# This used to be check_text for "not (want & _CHECKED_KINDS)" - it pinned the condition that
# made the per-site convention protect only the quantities the vocabulary had never been taught,
# and stop protecting a word the moment someone taught it. Teaching `head` is what exposed that.
# A text check could not have caught it, because the text was exactly what the check wanted. So
# it asks the engine instead: two plants, the same request, the same model answer.
def _site_speaks():
    from orchestrator import calc_authoring as _ca

    class _G:
        def __init__(self, rows): self.rows = rows
        def units_of(self, name):
            for r in self.rows:
                if r["name"] == name:
                    return r.get("units"), "numeric"
            return None, None

    _ir, _ln = _ca._input_rows, _ca._listed_name
    _ca._input_rows = lambda g: list(g.rows)
    _ca._listed_name = lambda a, g: a if any(r["name"] == a for r in g.rows) else None
    try:
        def why(rows, q, a):
            m = _ca._missing_needs([{"quantity": q, "attribute": a}], _G(rows))
            return m[0]["why"] if m else None
        in_m = [{"name": "Pump Head", "units": "m"}, {"name": "Suction Head", "units": "m"},
                {"name": "Discharge Pressure", "units": "kPa"}]
        in_kpa = [{"name": "Pump Head", "units": "kPa"}, {"name": "Suction Head", "units": "kPa"},
                  {"name": "Discharge Pressure", "units": "kPa"}]
        mixed = [{"name": "Tank Level", "units": "%"}, {"name": "Well Level", "units": "m"}]
        return (bool(why(in_m, "head", "Discharge Pressure")),
                why(in_kpa, "head", "Discharge Pressure") is None,
                why(mixed, "level", "Well Level") is None,
                why(mixed, "level", "Tank Level") is None)
    finally:
        _ca._input_rows, _ca._listed_name = _ir, _ln


check("...and the plant is asked about every need, not only the unteachable ones",
      _site_speaks, (True, True, True, True))
check_text("...bounded, like every other scan here", _ca_py, "MAX_SITE_ROWS")
# 2. The same threshold rule, on the engine that did not have it.
check_text("the threshold definition is shared, not copied", _ca_py,
           "from . import thresholds as _thr")
check_text("...and the display engine reads a rule's threshold", _th_py, "def rule_thresholds")
check_text("...through the lossless value form it travels in", _th_py, "def _rule_number")
check_text("a display's colour rules are guarded too", _dis_py, "def _rule_threshold_guard")
check_text("...dropping the rule rather than refusing the draft", _dis_py,
           "is still the trend that was asked for")
check_text("...and reading the bind through its normalised form", _dis_py,
           '"attr", "attribute", "tag", "name"')
check_text("...wired into the draft, not just defined", _dis_py,
           "_rule_guard = _rule_threshold_guard(doc, request, g)")
# 3. The folder that is not the bundle.
_ap19 = os.path.join(ROOT, "tools", "apply-patch.ps1")
if not os.path.isfile(_ap19):
    _ap19 = os.path.join(ROOT, "apply-patch.ps1")
check_text("apply-patch builds its plan from the shipped manifest", _ap19,
           "$manifest = @{}")
check_text("...and refuses a folder holding files the manifest does not name", _ap19,
           "are not part of this bundle")
check_text("...naming them, rather than copying them into the install root", _ap19,
           "$strangers")
check_text("...with a way through for someone who means it", _ap19, "IgnoreStrangers")
check("the behaviour suite covers all three",
      lambda: all(x in open(os.path.join(ROOT, "tools", "run-tests.py"), encoding="utf-8").read()
                  for x in ("part_site", "part_rules")), True)


print()
print("Round 20 - the convention on both engines, and the ways a guard gets itself switched off")
check_text("the convention is learned from the PLANT, not just the scope", _ca_py,
           "def _site_rows")
check_text("...preferring the index, which is already built and cached", _ca_py,
           "idx.input_rows()")
check_text("...and the display engine can read a cached index without building one", _cs_py,
           "def peek_index")
check_text("...which never builds and never reads", _cs_py, "Never builds, never reads")
check_text("a display symbol's binding is held to the same convention", _dis_py,
           "def _binding_convention_notes")
check("...defined exactly once",
      lambda: open(_dis_py, encoding="utf-8").read().count(
          "def _binding_convention_notes") == 1, True)
check("...and its note written exactly once",
      lambda: open(_dis_py, encoding="utf-8").read().count(
          "check the binding is the one you meant") == 1, True)
check_text("...noting rather than unbinding", _dis_py, "It NOTES rather than unbinds")
check_text("a label naming an asset is not a quantity", _dis_py, "def _label_names_an_asset")
check_text("...which is why a correct display stopped being questioned", _dis_py,
           "a correctly built display was questioned")
# The false positives: a number the person already gave, asked for again.
check_text("a grouped number is one number", _th_py, "_THOUSANDS_RE")
check_text("...and an exponent is a number too", _th_py, "_SCI_RE")
check_text("...and so is one written in words", _th_py, "def _spelled_numbers")
check_text("...with the matched span blanked, so 1,500 is never read as 1 and 500", _th_py,
           "would quietly ACCEPT a model that drafted 500")
check("the behaviour suite covers both directions",
      lambda: "part_convention" in open(os.path.join(ROOT, "tools", "run-tests.py"),
                                        encoding="utf-8").read(), True)


print()
print("Round 21 - a standard for an attribute's units, and a harness that can see it change")
_sel_py = os.path.join(describe, "routes_selftest.py")
_dt21 = os.path.join(ROOT, "tools", "diff-test.py")
# The asset model and the historian can disagree about an attribute's units; PremHist holds both
# and compares neither.
check_text("a declared unit of another kind than its tag is detectable", _cs_py,
           "def unit_disagreements")
check_text("...and reported by the selftest", _sel_py, "attribute_units")
check_text("a modelled-but-unwired attribute still states its units", _cs_py,
           "def declared_only_rows")
check_text("...without repeating a declaration the tag already answers", _cs_py,
           "the declaration is not repeated")
# Descriptive became normative.
check_text("an attribute has a STANDARD unit on this plant", _cs_py, "def unit_standard")
check_text("...derived, never configured", _cs_py, "a standard nobody maintains is worse")
check_text("...with no standard where usage is genuinely split", _cs_py,
           "must not be told it is wrong")
check_text("...and the convention held to it", _ca_py, "idx.standard_rows(_unit_class)")
check_text("...counted over every binding, not just the first", _cs_py, "def _unit_tally")
check_text("...which is what made the old answer depend on element order", _cs_py,
           "the FIRST element that binds it")
# The SQC helper had the same blind spots as the body guard, and worse consequences.
check_text("the SQC number helper reads grouped, spelled and exponent forms", _ca_py,
           "_thr.all_numbers_in(clean)")
check_text("...without reading a spelled duration as a limit", _ca_py, "_NOT_A_LIMIT_WORD_RE")
check_text("...and a grouped number survives the clause split", _ca_py,
           "protected = _thr._THOUSANDS_RE")
check_text("...as does the tail of a cued clause", _ca_py, "_NUMBERS_ONLY_RE")
# A harness that could not see three rounds of deliberate change.
check_text("the differential corpus reaches the number forms", _dt21, "limits 1,500 to 2,000")
check_text("...with a predicate that still means something", _dt21, "_rich")
check_text("...and says how wide it is, not only how much matched", _dt21, "functions compared")
# Checks that fail for the wrong reason, and logs in the package tree.
check_text("an absence check is blind to commentary", os.path.join(ROOT, "tools",
                                                                   "verify-fixes.py"),
           "def check_code")
check_text("the suite writes its logs to a temp directory", _RT,
           "PREMALYTICS_DESCRIBE_LOG")
check("the behaviour suite covers the standard",
      lambda: "part_units" in open(_RT, encoding="utf-8").read(), True)


print()
print("Round 22 - a lamp that can never light, the words a plant uses, and the two engines compared")
# A colour rule keyed on a state the tag never reports drew a lamp that can never light - worse
# than no rule, because the operator believes there is an alarm colour for that condition.
check_text("a state rule is checked against the states the tag reports", _dis_py,
           "def _state_rule_notes")
check_text("...naming the ones it does report", _cs_py, "is not one of them, so")
check_text("...and a spelling that differs only in case", _cs_py, "reports that state as")
check_text("...and a state rule on a numeric tag, which reports none", _cs_py,
           "reports no states, so")
check_text("...joined to its point through the binding", _dis_py, "def _bound_point")
check_text("...wired into the draft", _dis_py, "_state_rule_notes(doc, g)")
# Quantities the vocabulary had never heard of.
check_text("the vocabulary covers viscosity and turbidity", _ca_py, '("turbidity", r"\\bturbidit')
check_text("...hardness, salinity and moisture", _ca_py, '("salinity", r"\\bsalinit"')
check_text("...with shared units in one concentration class", _ca_py,
           "a unit cannot tell them apart")
check_text("...and the guard enforces them", _ca_py, '"viscosity", "turbidity"')
# The request as a fallback when the label names no quantity.
check_text("the request can stand in for a label that names no quantity", _dis_py,
           "def _request_quantities")
check_text("...only when one symbol can own it", _dis_py, "any other pairing is a guess")
check_text("...keyed on attribute names, not on unit kinds", _dis_py,
           'Deliberately NOT `_kind_classes`')
check_text("the display convention is held to the standard too", _dis_py,
           "idx.standard_rows(_uc)")
# The comparison nobody was making.
check("the two engines are compared against each other",
      lambda: "part_engines" in open(_RT, encoding="utf-8").read(), True)
check("...and the display engine defines no unit classifier of its own",
      lambda: "def _unit_class" not in open(_dis_py, encoding="utf-8").read(), True)
check("...nor its own threshold reader",
      lambda: all(x not in open(_dis_py, encoding="utf-8").read()
                  for x in ("def body_thresholds", "def all_numbers_in")), True)
check_text("...and a failed import says nothing rather than running toothless", _dis_py,
           "silently toothless")


print()
print("Round 23 - the first binding, the evidence a standard needs, and the state check on both")
_sel23 = os.path.join(describe, "routes_selftest.py")
# The root of the order dependence the standard worked around in r30.
check_text("a template attribute is reported from what MOST bindings say", _cs_py,
           "def _majority_tag")
check_text("...not from the first element that binds it", _cs_py,
           "Reporting the first element that binds")
check_text("...with ties broken on the text, so a run is repeatable", _cs_py,
           "never depends on the order elements came back in")
check_text("the point type comes the same way", _cs_py, "_majority_tag(b, None)[1]")
check_text("...and so do the plant-wide rows the physics checks read", _ca_py,
           "g.index.standard_rows(_unit_class)")
# How much evidence a standard needs before it refuses anything.
check_text("a standard refuses only on evidence", _cs_py, "MIN_FIRM_TOTAL")
check_text("...which thin but UNCONTESTED evidence still meets", _cs_py,
           "Thin evidence is only dangerous when it is CONTESTED")
check_text("...and the selftest separates the two", _sel23, "too_few_to_judge")
# The state check, on the engine that went a round without it.
check_text("a state verdict is written once", _cs_py, "def state_verdict")
check_text("...and its sentence once", _cs_py, "def state_note")
check_text("the calc engine checks a state in the body", _ca_py, "def _state_notes")
check_text("...resolving the states through the index when the row cannot", _ca_py,
           "a template scope had the type and nothing to join on")
check("neither engine defines a state verdict of its own",
      lambda: all("def state_verdict" not in open(os.path.join(orch, m), encoding="utf-8").read()
                  for m in ("calc_authoring.py", "display_authoring.py")), True)
# The request fallback, and the quantity a unit cannot identify.
check_text("a leftover quantity can own the one symbol with no label for it", _dis_py,
           "def _request_quantities")
check_text("...and only where there is no choice to make", _dis_py,
           "any other pairing is a guess")
check_text("a unit that cannot separate two quantities is separated by name", _ca_py,
           "def _binding_preference_notes")
check_text("...naming what the plant calls it", _ca_py, "carries that word")
check("the behaviour suite covers the lot",
      lambda: all(x in open(_RT, encoding="utf-8").read()
                  for x in ("part_parity", "part_engines")), True)


print()
print("Round 24 - one timing recorder, reached from both engines")
# Deliberately EVALUATED rather than string-matched. Most of this file confirms a file was
# copied; these import the thing and ask it. A `check_text` for "class Spend" would pass against
# two copies that had drifted apart, which is the defect being prevented.


def _spend_mod():
    from orchestrator import calc_scope as _cs
    return _cs


check("the timing recorder lives in calc_scope, where both engines can reach it",
      lambda: callable(getattr(_spend_mod(), "spent", None))
              and getattr(_spend_mod(), "Spend", None) is not None, True)
check("...and the calc engine uses that one rather than a second copy",
      lambda: (__import__("orchestrator.calc_authoring", fromlist=["x"])._Spend
               is _spend_mod().Spend), True)
check("...through the same context variable",
      lambda: (__import__("orchestrator.calc_authoring", fromlist=["x"])._SPEND
               is _spend_mod().SPEND), True)
check("neither engine defines a recorder of its own",
      lambda: all("class Spend" not in open(os.path.join(orch, m), encoding="utf-8").read()
                  for m in ("calc_authoring.py", "display_authoring.py")), True)
# `include` is what keeps the display engine from reporting a validate it never ran. Called here
# with real numbers, because the whole point is which KEYS come back.
check("a breakdown reports the four calc phases by default",
      lambda: sorted(k for k in _spend_mod().Spend().as_dict(1.0)
                     if k not in ("other_s", "slowest_call_s")),
      ["evidence_s", "ground_s", "model_s", "validate_s"])
check("...and only the phases a caller asks for",
      lambda: sorted(k for k in _spend_mod().Spend().as_dict(
          1.0, include=("ground_s", "model_s", "evidence_s"))
          if k not in ("other_s", "slowest_call_s")),
      ["evidence_s", "ground_s", "model_s"])


def _unaccounted():
    sp = _spend_mod().Spend()
    sp.add("ground_s", 1.0)
    sp.add("model_s", 2.0)
    return round(sp.as_dict(5.0, include=("ground_s", "model_s"))["other_s"], 3)


check("...with the seconds no phase claimed reported as unaccounted for", _unaccounted, 2.0)
check("recording with no request in flight is a no-op, not a crash",
      lambda: (_spend_mod().SPEND.set(None), _spend_mod().spent("ground_s", 1.0),
               _spend_mod().spent("no_such_field_s", 1.0), True)[-1], True)
# Both logs carry it, or a week of runs is still half guesswork.
check("both describe logs pass the breakdown through to disk",
      lambda: all('"spent"' in open(os.path.join(orch, m), encoding="utf-8").read()
                  for m in ("calc_describe_log.py", "display_describe_log.py")), True)
check("...and the report reads it out of both",
      lambda: "_spent_median" in open(os.path.join(ROOT, "tools", "describe-report.py"),
                                      encoding="utf-8").read(), True)


print()
print("Round 25 - the phases nothing was counting, and a tool that breaks the code on purpose")
# r60 shipped a breakdown believed complete. Listing every `await` in both drafting bodies
# against the timed regions found six plant reads no phase claimed, an embedding call on the
# refusal path, and no breakdown at all on the answers that cost the most.
check("the recorder knows the refusal path's embedding call",
      lambda: "suggest_s" in _spend_mod().Spend().as_dict(
          1.0, include=("ground_s", "model_s", "evidence_s", "suggest_s")), True)
check("...and it is not folded into the model's time, where nobody would find it",
      lambda: "suggest_s" in getattr(_spend_mod().Spend, "__slots__", ()), True)


def _display_mod():
    from orchestrator import display_authoring as _da
    return _da


# Timed on the HELPER, not at its call sites: `_lookup_points` has two callers, and wiring call
# sites is how one of them came to be uncounted for six bundles.
for _h in ("_lookup_points", "_lookup_images", "_lookup_elements", "_suggest_semantic"):
    check(f"{_h} carries its own timer",
          (lambda h=_h: hasattr(getattr(_display_mod(), h, None), "__wrapped__")), True)

# The mutation harness. Its registry names a line of source per mutation; when that line is
# edited the mutation silently stops applying, and a tool that reports "killed" about an edit it
# never made is worse than no tool. Checked here so a stale anchor is caught in seconds rather
# than after eleven suite runs.
_MUT = os.path.join(ROOT, "tools", "mutate.py")
check("tools/mutate.py ships", lambda: os.path.isfile(_MUT), True)
if os.path.isfile(_MUT):
    def _mutations():
        import importlib.util
        spec = importlib.util.spec_from_file_location("_mutate", _MUT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.MUTATIONS

    check("...and every mutation it claims to make still applies",
          lambda: sorted(m["name"] for m in _mutations()
                         if open(os.path.join(ROOT, m["file"]),
                                 encoding="utf-8").read().count(m["old"]) != 1), [])
    check("...with each one naming the assertions it must break",
          lambda: sorted(m["name"] for m in _mutations()
                         if not m.get("kills") and not m.get("expect_broad")), [])
    check("...and it covers both engines, not one of a matched pair",
          lambda: len({m["file"] for m in _mutations()}) >= 3, True)
    # A lock under tools/ is held for the whole run, so it trips the suite's own stray-file
    # check on every mutation. It belongs in the temp directory.
    check("...and its lock is not written into the package tree",
          lambda: "tempfile.gettempdir()" in open(_MUT, encoding="utf-8").read(), True)


print()
print("Round 26 - a report that can be read on the machine it is for")
# Three occasions now: fire-guards (r45), the report (r57), the report again (r62) - a tool runs,
# works, and prints one blank line, because output from a CHILD PROCESS does not reach the
# scrollback there. A .cmd is a child process; so is a .ps1 started with `powershell -File`. What
# reaches the screen is a script running IN the session that re-emits the output itself.
_RPS = os.path.join(ROOT, "tools", "describe-report.ps1")
check("tools/describe-report.ps1 ships", lambda: os.path.isfile(_RPS), True)
if os.path.isfile(_RPS):
    check_text("...and it captures the interpreter's output instead of letting it go to the console",
               _RPS, "$lines = & $py @call 2>&1")
    check_text("...and re-emits it through the session, which is what makes it visible",
               _RPS, "foreach ($line in $lines) { Write-Host $line }")
    check_text("...stderr included, so a traceback is not as silent as the success was",
               _RPS, "2>&1")
    # A declared parameter would swallow the report's own `--engine` / `--since` flags: PowerShell
    # binds anything starting with a dash to THIS script before the interpreter ever sees it.
    check_code("...and declares no parameters, so --engine reaches describe-report.py",
               _RPS, "param(", present=False)
    check("...and says where to look when there is genuinely no output",
          lambda: "produced no output" in open(_RPS, encoding="utf-8").read(), True)


print()
print("The package files (text checks)")
check_text("seed: calcs query is paginated", os.path.join(ROOT, "seed_examples.py"),
           "/api/v1/calcs?")
check_text("seed: --late honours seed_plant's result", os.path.join(ROOT, "seed_examples.py"),
           "rc = 1 if seed_assets.seed_plant")
check_text("seed: reports what it actually did", os.path.join(ROOT, "seed_examples.py"),
           'print("EXAMPLES ')
check_text("seed: qa_approve compares with name_key", os.path.join(ROOT, "seed_examples.py"),
           "approve = {name_key(n) for n in")
# The late pass must bind the digital state set too, not just the tag attribute: seed_states only
# binds SIM-PMP-5xx.STATE points that existed when it ran, so a pump whose state tag reported late
# kept its raw 0..3 codes instead of Stopped / Starting / Running / Tripped.
check_text("seed: --late binds the digital state set as well",
           os.path.join(ROOT, "seed_examples.py"), "seed_assets.seed_states(api, DATASET)")
check_text("seed: --late says so plainly when there is no hierarchy yet",
           os.path.join(ROOT, "seed_examples.py"), "there is no hierarchy to bind")
check_code("start: the hardcoded examples line is gone",
           os.path.join(ROOT, "start-premhist-qa.ps1"),
           "4 displays (Displays tab)", present=False)
check_text("start: seedlate no longer blocks a restart",
           os.path.join(ROOT, "start-premhist-qa.ps1"), '-ne "seedlate"')
check_text("start: Add-Rec returns the record", os.path.join(ROOT, "start-premhist-qa.ps1"),
           "return $rec")
check_text("qa-common: the viewer URL is probed",
           os.path.join(ROOT, "qa-common.ps1"), "function Get-QaViewerUrl")
check_text("qa-common: Wait-QaReady takes a record",
           os.path.join(ROOT, "qa-common.ps1"), "procOrRec")
# Round 12: the three scripts that had never been patched.
check_text("stop: a part that did not stop keeps its record",
           os.path.join(ROOT, "stop-premhist-qa.ps1"), "did NOT stop and are still running")
check_text("stop: and the pid file is only removed when all are gone",
           os.path.join(ROOT, "stop-premhist-qa.ps1"), "if ($alive.Count -eq 0)")
check_text("switch: does not claim success with a broken engine",
           os.path.join(ROOT, "switch-describe-model.ps1"), "but an engine does not import")
check_text("switch: notices it is reading another settings file",
           os.path.join(ROOT, "switch-describe-model.ps1"), "not the $chosen just chosen")
check_text("uninstall: a locked file does not abort it halfway",
           os.path.join(ROOT, "uninstall-premhist-qa.ps1"), "could not be removed")
check_text("uninstall: and it says the install is only partly gone",
           os.path.join(ROOT, "uninstall-premhist-qa.ps1"), "PARTLY uninstalled")
check_text("setup: no false 'Nothing was changed'",
           os.path.join(ROOT, "setup-premhist-qa.ps1"), "stoppedIt")
check_text("qa-common: the display log is pointed at logs\\",
           os.path.join(ROOT, "qa-common.ps1"), "PREMALYTICS_DISPLAY_DESCRIBE_LOG")
check_text("diagnose: both Describe logs are read",
           os.path.join(ROOT, "tools", "diagnose-describe.ps1"), "display_describe_log.jsonl")
check_text("README: the display log is documented",
           os.path.join(ROOT, "README-QA.md"), "logs\\display_describe_log.jsonl")
for _ci in ("ci-glyph-catalog.sh", "ci-glyph-catalog.cmd", "ci-glyph-catalog.yml"):
    check(f"tools/{_ci} ships", (lambda p=_ci: os.path.isfile(os.path.join(ROOT, "tools", p))), True)

# The patch applier itself. It used to copy a FIXED LIST of orchestrator file names, which left
# display_glyphs.py and the three routes_*.py behind while reporting success - so a verifier run
# could fail on files that were sitting in the folder the tester had just unzipped. These two
# checks exist so that regression cannot come back unnoticed.
_ap = os.path.join(ROOT, "tools", "apply-patch.ps1")
if not os.path.isfile(_ap):
    _ap = os.path.join(ROOT, "apply-patch.ps1")
if os.path.isfile(_ap):
    check_text("apply-patch enumerates describe\\ instead of listing it", _ap,
               'Get-ChildItem $srcDescribe -File -Filter *.py')
    check_text("apply-patch names any file it cannot place", _ap, "$unplanned")
    check_text("apply-patch does not patch a backup copy by mistake", _ap, "patch-backup")
    check_text("apply-patch has a -Yes switch (no prompt needed)", _ap, '[switch]$Yes')
    check_code("...and its confirmation is not case-sensitive", _ap, "-cne \"YES\"", present=False)
else:
    print("  [skip] apply-patch.ps1 is not kept in the install (it lives in the bundle)")

print()
print("=" * 72)
print(f"{len(PASS)} passed, {len(FAIL)} failed")
_tot = len(PASS) + len(FAIL)
if _tot:
    print(f"{len(TEXTUAL)} of {_tot} ({100 * len(TEXTUAL) // _tot}%) match a literal string in "
          f"source rather than evaluating anything;")
    print("they confirm a file was copied, not that it behaves - run tools\\run-tests.py for that.")
if FAIL:
    print("\nNot landed:")
    for n in FAIL:
        print(f"  - {n}")
    print("\nA failure here usually means that file was not copied, or was copied to the")
    print("package folder but Setup.cmd has not been run since.")
sys.exit(1 if FAIL else 0)
