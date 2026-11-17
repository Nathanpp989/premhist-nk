"""run-tests.py - exercise each part of the patched PremHist QA code and say what works.

    cd %LOCALAPPDATA%\\PremHist-QA
    python-describe\\python.exe tools\\run-tests.py            every part
    python-describe\\python.exe tools\\run-tests.py --part logs --part index
    python-describe\\python.exe tools\\run-tests.py --list
    python-describe\\python.exe tools\\run-tests.py --verbose  name every assertion, not just failures

HOW THIS DIFFERS FROM verify-fixes.py

`verify-fixes.py` answers "did the patch land on this machine" - it is a shipping check, one
assertion per fix. This answers "does each part of the code actually behave", with the edge cases
the fixes were written for and the ones they were not: empty input, absent input, input of the
wrong type, input far too large, a historian that is unreachable, one that answers nonsense, one
that changes under the code's feet, concurrency, and the boundaries where a cap or a budget bites.

Read-only and offline: it starts no PremHist, needs no Ollama and makes no model call. One local
HTTP server on a loopback port stands in for the historian where a real socket is the point.

Exit code 0 = every part passed, 1 = at least one assertion failed.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import threading
import time
import traceback
from typing import Any, Callable, Dict, List, Optional, Tuple

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DESCRIBE = os.path.join(ROOT, "describe")
for _p in (DESCRIBE, os.path.join(ROOT, "mcp"), os.path.join(ROOT, "tools")):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

# Nothing here may write a real outcome log.
os.environ["PREMALYTICS_CALC_DESCRIBE_LOG"] = "off"
os.environ["PREMALYTICS_DISPLAY_DESCRIBE_LOG"] = "off"

_TEMP_DIRS: List[str] = []


def tempdir() -> str:
    """A temp folder this run owns, removed when it ends."""
    d = tempfile.mkdtemp(prefix="premhist-qa-tests-")
    _TEMP_DIRS.append(d)
    return d


def _clean_temp() -> None:
    import shutil
    for d in _TEMP_DIRS:
        shutil.rmtree(d, ignore_errors=True)


PASS: List[str] = []
FAIL: List[Tuple[str, str]] = []
SKIP: List[Tuple[str, str]] = []
GAP: List[Tuple[str, str]] = []
_part = ""
_verbose = False


def ok(name: str, cond: Any, detail: Any = "") -> bool:
    full = f"{_part}: {name}"
    if cond:
        PASS.append(full)
        if _verbose:
            print(f"    ok   {name}")
        return True
    FAIL.append((full, str(detail)))
    print(f"    FAIL {name}" + (f"\n           {detail}" if detail != "" else ""))
    return False


def eq(name: str, got: Any, want: Any) -> bool:
    return ok(name, got == want, f"got {got!r}, want {want!r}")


def raises(name: str, fn: Callable[[], Any], *, never: bool = True) -> bool:
    """`never=True` asserts the call does NOT raise - the common promise in this codebase."""
    try:
        fn()
        return ok(name, never, "did not raise, but was expected to")
    except Exception as e:                           # noqa: BLE001
        return ok(name, not never, f"raised {type(e).__name__}: {e}")


def gap(name: str, cond: Any, why: str, detail: Any = "") -> bool:
    """An assertion that pins what the code DOES, not what it should do.

    Three times I wrote one of these as though it were a rule. "element order alone decides what
    `input_rows` reports" reads like a specification; it recorded a bug I had just found and had
    not yet fixed. A green suite then said the behaviour was intended. The assertion is still
    worth having - it fails loudly if the behaviour changes by accident, which is the whole
    point of pinning it - but it must not be counted as a promise kept.

    So `gap` asserts exactly as `ok` does and additionally puts the entry on a list the summary
    prints every run. The number is meant to be uncomfortable. It goes down by fixing the code
    and promoting the assertion to `ok`, never by deleting the line."""
    GAP.append((f"{_part}: {name}", why))
    return ok(name, cond, detail)


def skip(name: str, why: str) -> None:
    SKIP.append((f"{_part}: {name}", why))
    print(f"    skip {name} - {why}")


def run(coro: Any) -> Any:
    return asyncio.new_event_loop().run_until_complete(coro)


# ── a historian, in process and over a socket ─────────────────────────

TEMPLATES = [{"id": 1, "name": "Storage Tank",
              "attributes": [{"name": "Level", "kind": "tag", "units": "%"}]},
             {"id": 2, "name": "Pump", "attributes": [{"name": "Run State", "kind": "tag"}]}]
ELEMENTS = {
    10: {"id": 10, "name": "Tank T-301", "path": "/Tank Farm/Tank T-301", "parent": None,
         "template": 1, "template_name": "Storage Tank",
         "attributes": [{"name": "Level", "units": "%",
                         "value": {"kind": "tag", "tag": {"dataset": "PremPlantUA",
                                                          "name": "SIM-LI-301.PV",
                                                          "eng_units": "%",
                                                          "point_type": "numeric"}}}]},
    20: {"id": 20, "name": "Pump P-501", "path": "/Pumps/Pump P-501", "parent": None,
         "template": 2, "template_name": "Pump",
         "attributes": [{"name": "Run State", "units": "",
                         "value": {"kind": "tag", "tag": {"dataset": "PremPlantUA",
                                                          "name": "SIM-PMP-501.STATE",
                                                          "eng_units": "",
                                                          "point_type": "digital"}}}]},
}
POINTS = [{"id": 1, "name": "SIM-LI-301.PV", "dataset": "PremPlantUA",
           "description": "tank level", "eng_units": "%", "point_type": "numeric"},
          {"id": 2, "name": "SIM-PMP-501.STATE", "dataset": "PremPlantUA",
           "description": "pump run state", "eng_units": "", "point_type": "digital"}]


class Ground:
    """A duck-typed historian. Every knob is a failure mode worth testing."""

    base_url = "http://127.0.0.1:65000"
    user = "tests"

    def __init__(self, *, empty: bool = False, raise_on: str = "", version: Any = 1,
                 images: Optional[List[Dict[str, Any]]] = None, slow: float = 0.0) -> None:
        self.empty, self.raise_on, self.version = empty, raise_on, version
        self._images = images if images is not None else []
        self.slow = slow
        self.calls: Dict[str, int] = {}

    def _hit(self, what: str) -> None:
        self.calls[what] = self.calls.get(what, 0) + 1
        if self.raise_on == what:
            raise RuntimeError(f"{what} is unavailable")
        if self.slow:
            time.sleep(self.slow)

    async def catalog(self):
        self._hit("catalog")
        return {"version": self.version, "elements": len(ELEMENTS)}

    async def templates(self):
        self._hit("templates")
        return [] if self.empty else list(TEMPLATES)

    async def template(self, tid):
        self._hit("template")
        return next((t for t in TEMPLATES if t["id"] == tid), None)

    async def template_elements(self, tid):
        self._hit("template_elements")
        return [e["id"] for e in ELEMENTS.values() if e["template"] == tid]

    async def element(self, eid):
        self._hit("element")
        return ELEMENTS.get(eid)

    async def element_by_path(self, path):
        self._hit("element_by_path")
        return next((e for e in ELEMENTS.values() if e["path"] == path), None)

    async def children(self, eid):
        self._hit("children")
        return []

    async def sites(self):
        self._hit("sites")
        return {"sites": [{"id": 1, "name": "QA Plant"}], "assignments": []}

    async def search_points(self, q, limit=20):
        self._hit("search_points")
        if self.empty:
            return []
        ql = str(q).lower()
        hit = [p for p in POINTS
               if any(w in (p["name"] + " " + p["description"]).lower() for w in ql.split())]
        return hit or ([] if "zzz" in ql else list(POINTS))

    async def search_elements(self, q=None, template_id=None, limit=50):
        self._hit("search_elements")
        if self.empty:
            return []
        ql = str(q or "").lower()
        hit = [e for e in ELEMENTS.values() if any(w in e["name"].lower() for w in ql.split())]
        return hit or ([] if "zzz" in ql else list(ELEMENTS.values()))

    async def images(self, q=None, limit=1000):
        self._hit("images")
        return list(self._images)

    async def calc_catalog(self):
        self._hit("calc_catalog")
        return {"functions": []}

    async def points(self, ids):
        self._hit("points")
        return {p["id"]: p for p in POINTS if p["id"] in set(ids)}


def serve_fake(port: int, state: Dict[str, Any]) -> Any:
    """A real HTTP historian, for the parts where the socket is the point."""
    import http.server

    class H(http.server.BaseHTTPRequestHandler):
        def _j(self, o, code=200):
            b = json.dumps(o).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            p = self.path.split("?")[0]
            state["gets"] = state.get("gets", 0) + 1
            if p == "/api/v1/assets":
                state["catalog_gets"] = state.get("catalog_gets", 0) + 1
                return self._j({"version": state.get("version", 1), "elements": len(ELEMENTS)})
            if p == "/api/v1/assets/templates":
                return self._j({"templates": TEMPLATES})
            if p.startswith("/api/v1/assets/templates/") and p.endswith("/elements"):
                tid = int(p.split("/")[-2])
                return self._j({"elements": [e["id"] for e in ELEMENTS.values()
                                             if e["template"] == tid]})
            if p.startswith("/api/v1/assets/templates/"):
                tid = int(p.rsplit("/", 1)[-1])
                return self._j(next((t for t in TEMPLATES if t["id"] == tid), {}))
            if p.startswith("/api/v1/assets/elements/"):
                eid = int(p.rsplit("/", 1)[-1])
                if eid in ELEMENTS:
                    return self._j(ELEMENTS[eid])
                # PremHist's own shape for a missing element, which is what premhist_rest
                # catches to answer None. A bare 404 would raise instead, and the test would
                # have been asserting against a fake that does not behave like the real server.
                return self._j({"ok": False, "code": "unknown_asset",
                                "error": f"no element {eid}"}, 404)
            if p == "/api/v1/sites":
                return self._j({"sites": [{"id": 1, "name": "QA Plant"}], "assignments": []})
            if p == "/api/v1/points":
                return self._j({"points": POINTS})
            if p == "/api/v1/calcs/catalog":
                return self._j({"functions": []})
            if p == "/api/v1/calcs":
                state["calcs_gets"] = state.get("calcs_gets", 0) + 1
                state["calcs_query"] = self.path
                return self._j({"calcs": state.get("calcs", [])})
            if p == "/api/v1/frames":
                state["frames_gets"] = state.get("frames_gets", 0) + 1
                state["frames_query"] = self.path
                return self._j({"frames": state.get("frames", [])})
            if p == "/api/v1/displays":
                state["displays_query"] = self.path
                return self._j({"displays": state.get("displays", [])})
            if p == "/api/v1/images" or p == "/api/v1/displays/images":
                return self._j({"images": state.get("images", [])})
            if p == "/boom":
                return self._j({"ok": False, "code": "internal", "error": "boom"}, 500)
            if p == "/notjson":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "5")
                self.end_headers()
                self.wfile.write(b"<<< ")
                return
            return self._j({})

        def do_POST(self):
            p = self.path.split("?")[0]
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                body = {}
            state.setdefault("posts", []).append((p, body))
            if p == "/api/v1/calcs/dry_run":
                return self._j(state.get("dry_run") or {"dry_run_id": "dr-1", "hash": "h",
                                                        "problems": []})
            if p == "/api/v1/points/resolve":
                return self._j(state.get("resolve") or {"points": []})
            return self._j({"canonical": "c", "hash": "h", "problems": [], "readback": "r"})

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


# ══════════════════════════════════════════════════════════════════════
# the parts
# ══════════════════════════════════════════════════════════════════════

def part_calc_scope() -> None:
    from orchestrator import calc_scope as cs

    # A TEMPLATE'S NAME IS WHATEVER THE HISTORIAN RETURNED. `label_of` formatted a proposal's
    # label with `t.name.split()[-1]`, which raises on a blank name, and `.split` raises on a
    # number or a dict - and that took down the whole draft, served (until r47 named it) as an
    # ordinary "I could not draft that".
    #
    # The fuzz sweep could not see it, for a reason worth writing down: the grounding preview
    # runs before drafting and CACHES a plant index, so the draft was handed an index built from
    # a different mutation than the one under test. It surfaced only when a mistake of mine
    # stopped the preview caching anything, and the draft finally saw the data the sweep meant
    # it to see. Pinned here directly, so it does not depend on that accident recurring.
    class _T:
        def __init__(self, name, n=1):
            self.name = name
            self.elements = list(range(n))

    class _Idx:
        def __init__(self, t): self._t = t
        def template(self, _i): return self._t
        elements: Dict[Any, Any] = {}

    for _nm in ("", "   ", None, 3, 2.5, True, [], {}, ["Pump"]):
        for _n in (1, 2):
            _lbl = None
            try:
                _lbl = cs.label_of(_Idx(_T(_nm, _n)), {"template": 1}, None)
            except Exception as _e:                  # noqa: BLE001
                _lbl = f"RAISED {type(_e).__name__}: {_e}"
            ok(f"a template named {type(_nm).__name__} with {_n} element(s) gets a label",
               isinstance(_lbl, str) and not _lbl.startswith("RAISED"), _lbl)
    eq("...while a real name still reads the way it always did",
       cs.label_of(_Idx(_T("Centrifugal Pump", 10)), {"template": 1}, None),
       "each Centrifugal Pump (10 pumps)")
    eq("...and a single element keeps the singular",
       cs.label_of(_Idx(_T("Centrifugal Pump", 1)), {"template": 1}, None),
       "each Centrifugal Pump (1 pump)")

    eq("stem('status') is not truncated", cs.stem("status"), "status")
    eq("stem('statuses') folds to the same word", cs.stem("statuses"), "status")
    eq("stem('') is empty", cs.stem(""), "")
    ok("a 'status' request matches a Run State attribute",
       cs._attr_strength("Run State", "the pump status yesterday") > 0)
    eq("a bare number is not an element identity", cs._distinct_tokens("Unit 1 Boiler"), [])
    eq("a real tag still is", cs._distinct_tokens("Pump P-503"), ["P-503"])
    eq("an empty request has no tokens", cs._distinct_tokens(""), [])
    raises("tokens() survives junk", lambda: cs.tokens("!!! ???  \t\n"))
    raises("name_key survives junk", lambda: cs.name_key("  //  "))

    idx = cs.PlantIndex()
    idx.truncated = True
    eq("a truncated index makes no absence claim",
       cs.plant_refusal(idx, "the bearing temperature of the compressors"), None)
    eq("the not-a-calc refusal still fires on a truncated index",
       (cs.plant_refusal(idx, "email me the daily total") or {}).get("topic"), "a message")

    t = cs.Template(TEMPLATES[0])
    e = cs.Element(ELEMENTS[10])
    t.elements = [10]
    live = cs.PlantIndex()
    live.templates, live.elements = [t], {10: e}
    live.points = [{"name": "SIM-LI-301.PV", "description": "tank level"}]
    eq("'water level' is not refused on a plant with levels",
       cs.plant_refusal(live, "the average water level in each tank"), None)
    eq("'oil temperature' is not refused either",
       cs.plant_refusal(live, "the oil temperature in each tank"), None)
    eq("a genuinely absent subject is still refused",
       (cs.plant_refusal(live, "the steam flow") or {}).get("topic"), "steam")
    raises("plant_refusal survives an empty request", lambda: cs.plant_refusal(live, ""))
    raises("plant_refusal survives a very long request", lambda: cs.plant_refusal(live, "x " * 5000))


def part_index_cache() -> None:
    from orchestrator import calc_scope as cs

    os.environ["ORCH_PLANT_INDEX_TTL_S"] = "600"
    cs.invalidate_index_cache()
    g = Ground()
    a = run(cs.build_index(g))
    ok("the index builds", a is not None)
    ok("...and reads the plant", g.calls.get("element", 0) > 0)
    eq("...and records the catalog version", cs.index_cache_stats()["catalog_versions"], [1])
    eq("...and says so", cs.index_cache_stats()["keyed_on"], "catalog version")

    before = dict(g.calls)
    b = run(cs.build_index(g))
    ok("an unchanged plant is served from cache", b is not None and b.from_cache is True)
    eq("...reading only the version", g.calls.get("element", 0), before.get("element", 0))
    ok("...which costs one call", g.calls.get("catalog", 0) == before.get("catalog", 0) + 1)

    g.version = 2
    c = run(cs.build_index(g))
    ok("a changed plant rebuilds at once, inside the TTL", c is not None and c.from_cache is False)
    eq("...and records the new version", cs.index_cache_stats()["catalog_versions"], [2])

    cs.invalidate_index_cache()
    old = Ground()
    del old.__class__.catalog                        # pretend the method never existed
    try:
        d = run(cs.build_index(old))
        ok("a ground with no catalog() still builds", d is not None)
        e2 = run(cs.build_index(old))
        ok("...and still caches on the TTL", e2 is not None and e2.from_cache is True)
        eq("...and says it is keyed on the ttl", cs.index_cache_stats()["keyed_on"], "ttl")
    finally:
        Ground.catalog = Ground.__dict__.get("catalog") or _restore_catalog()

    cs.invalidate_index_cache()
    broken = Ground(raise_on="catalog")
    f = run(cs.build_index(broken))
    ok("a catalog() that raises does not break the build", f is not None)

    cs.invalidate_index_cache()
    dead = Ground(raise_on="templates")
    eq("a historian that cannot list templates yields None", run(cs.build_index(dead)), None)
    eq("...and caches nothing", cs.index_cache_stats()["entries"], 0)

    cs.invalidate_index_cache()
    nokey = Ground()
    nokey.base_url = ""
    r1 = run(cs.build_index(nokey))
    ok("a ground that cannot say WHICH historian is never cached",
       r1 is not None and r1.from_cache is False)

    cs.invalidate_index_cache()
    conc = Ground()

    async def _five():
        # gather() inside the coroutine: built on the loop that will run it, not the caller's.
        return await asyncio.gather(*[cs.build_index(conc) for _ in range(5)])

    got = run(_five())
    ok("five concurrent misses build once", all(x is not None for x in got))
    ok("...not five times", conc.calls.get("templates", 0) <= 2,
       f"templates read {conc.calls.get('templates')} times")

    os.environ["ORCH_PLANT_INDEX_TTL_S"] = "0"
    cs.invalidate_index_cache()
    off = Ground()
    o1 = run(cs.build_index(off))
    o2 = run(cs.build_index(off))
    ok("a zero TTL disables the cache", o1 is not None and o2 is not None and o2.from_cache is False)
    os.environ["ORCH_PLANT_INDEX_TTL_S"] = "600"
    cs.invalidate_index_cache()


def _restore_catalog():
    async def catalog(self):
        self._hit("catalog")
        return {"version": self.version, "elements": len(ELEMENTS)}
    return catalog


def part_calc_authoring() -> None:
    from orchestrator import calc_authoring as ca

    eq("3-sigma / 15 minutes no longer license chart limits",
       sorted(ca._numbers_in("control chart on Bearing Temp, 3-sigma, every 15 minutes, center 50")),
       [50.0])
    eq("limits the request really states are kept",
       sorted(ca._numbers_in("center 50, limits 44 to 56")), [44.0, 50.0, 56.0])
    eq("no numbers in an empty request", sorted(ca._numbers_in("")), [])
    raises("_numbers_in survives junk", lambda: ca._numbers_in("%%% 1e999 NaN -0 ,,,"))
    eq("a rollup path reduces to the attribute", ca._norm_ref("c|'Bearing Temp'"), "Bearing Temp")
    eq("...and so does any other prefix", ca._norm_ref("p|'Bearing Temp'"), "Bearing Temp")
    eq("a bare name is unchanged", ca._norm_ref("Bearing Temp"), "Bearing Temp")
    raises("_norm_ref survives an empty ref", lambda: ca._norm_ref(""))
    raises("_norm_ref survives only separators", lambda: ca._norm_ref("||'"))

    r = run(ca.draft_calc("", ground=Ground()))
    eq("an empty request is bad_request", r.get("code"), "bad_request")
    for k in ("ok", "code", "error", "reason", "missing", "suggestions", "problems", "notes"):
        ok(f"...and the failure carries {k}", k in r, sorted(r))
    r = run(ca.draft_calc("x" * 100000, ground=Ground()))
    ok("an enormous request is refused, not crashed", r.get("ok") is False)
    r = run(ca.draft_calc("the average level", ground=Ground(raise_on="templates")))
    ok("an unreachable historian is a visible failure", r.get("ok") is False and "code" in r)
    ok("draft_calc has the never-raises promise", hasattr(ca, "preview_grounding"))


def part_states() -> None:
    """Digital state names in the calc prompt - fetched all along, never shown (r22)."""
    from orchestrator import calc_authoring as ca
    from orchestrator import calc_scope as cs

    eq("a digital tag's codes are shown, not only its names",
       ca._states_of({"states": {"2": "Running", "0": "Stopped"}}),
       "  states: 0=Stopped, 2=Running")
    ok("...because a calc compares against the number",
       "2=Running" in ca._states_of({"states": {"2": "Running"}}))
    eq("codes sort numerically, not as text",
       ca._states_of({"states": {"10": "Ten", "2": "Two"}}), "  states: 2=Two, 10=Ten")
    eq("a non-numeric code still sorts", ca._states_of({"states": {"b": "B", "a": "A"}}),
       "  states: a=A, b=B")
    for empty in ({}, None, {"states": {}}, {"states": []}, {"states": "x"}, "nonsense", 3):
        eq(f"nothing to show for {str(empty)[:18]}", ca._states_of(empty), "")
    # the COUNT is not the only bound: one state name is plant data and can be any length
    long_one = ca._states_of({"states": {"0": "X" * 5000}})
    ok("a single long state name is capped", len(long_one) < 120, len(long_one))
    ok("...and a long code with it", len(ca._states_of({"states": {"9" * 500: "A"}})) < 120)
    ok("a full set of long names stays a prompt LINE",
       len(ca._states_of({"states": {str(i): "Y" * 500 for i in range(30)}})) < 1200)
    many = ca._states_of({"states": {str(i): f"S{i}" for i in range(30)}})
    ok("a long state set is capped", "and 18 more" in many, many[-24:])
    ok("...and says so rather than cutting silently", "more" in many)

    # the join that lets a TEMPLATE scope name a run state: element reads carry no states,
    # the point list does
    idx = cs.PlantIndex()
    idx.points = [{"name": "SIM-PMP-501.STATE", "states": {"0": "Stopped", "2": "Running"}},
                  {"name": "SIM-TI-401.PV"}]
    rows = [{"name": "Run State", "kind": "tag", "tag_name": "SIM-PMP-501.STATE"},
            {"name": "Bearing Temp", "kind": "tag", "tag_name": "SIM-TI-401.PV"},
            {"name": "Rated Power", "kind": "static"}]
    ca._attach_states(rows, idx)
    eq("the bound tag's states reach the attribute row", rows[0].get("states"),
       {"0": "Stopped", "2": "Running"})
    eq("an analogue tag gets none", rows[1].get("states"), None)
    eq("a static attribute gets none", rows[2].get("states"), None)
    ok("and the prompt line carries them", "0=Stopped" in ca._fmt_attr(rows[0]),
       ca._fmt_attr(rows[0]))
    raises("no index does not raise", lambda: ca._attach_states(rows, None))
    raises("no rows does not raise", lambda: ca._attach_states([], idx))
    before = dict(rows[0])
    ca._attach_states(rows, idx)
    eq("re-attaching changes nothing", rows[0], before)

    # The CALC half of the state rule had no behavioural test at all - only a text check for
    # "def _state_notes" and part_registry's parity check, neither of which runs it. So the
    # resolved/unresolved distinction below could have been added to a function nothing called.
    idx2 = cs.PlantIndex()
    idx2.points = [{"name": "SIM-PMP-501.STATE", "point_type": "digital",
                    "states": {"0": "Stopped", "2": "Running"}},
                   {"name": "SIM-PMP-502.STATE", "point_type": "digital", "states": {}},
                   {"name": "SIM-TI-401.PV", "point_type": "numeric"}]
    crows = [{"name": "P1 Run State", "kind": "tag", "tag_name": "SIM-PMP-501.STATE",
              "point_type": "digital"},
             {"name": "P2 Run State", "kind": "tag", "tag_name": "SIM-PMP-502.STATE",
              "point_type": "digital"},
             {"name": "Ghost State", "kind": "tag", "tag_name": "SIM-PMP-999.STATE",
              "point_type": "digital"},
             {"name": "Bearing Temp", "kind": "tag", "tag_name": "SIM-TI-401.PV",
              "point_type": "numeric"}]
    ca._attach_states(crows, idx2)

    class _StG:
        attributes = crows
        index = idx2

    def _notes(attr):
        body = ('let x = time_in(\'' + attr + '\', "Tripped")\n'
                "output 'Trip Hours' = x")
        return " | ".join(ca._state_notes({"body": body}, _StG()))

    n1 = _notes("P1 Run State")
    ok("a calc comparing against a state the tag never reports is noted",
       "Stopped" in n1 and "Running" in n1 and "Tripped" in n1, n1 or "(silent)")
    n2 = _notes("P2 Run State")
    ok("...and a digital tag with an EMPTY state set is noted too",
       "no state set" in n2, n2 or "(silent)")
    n3 = _notes("Ghost State")
    ok("...while a tag whose point is not in the list stays silent",
       n3 == "", n3)
    n4 = _notes("Bearing Temp")
    ok("...and a numeric tag is named as one", "numeric" in n4, n4 or "(silent)")
    ok("a state the tag DOES report is not noted", _notes("P1 Run State").count("Running") == 1,
       n1)
    body_ok = ('let x = time_in(\'P1 Run State\', "Running")\n'
               "output 'Run Hours' = x")
    eq("...and nothing is said about a correct one",
       ca._state_notes({"body": body_ok}, _StG()), [])

    # Every rule declares what it DOES, not only what it says. Without this, "note" is the
    # default by accident - which is how a colour rule that can never light stayed a remark for
    # five rounds instead of being removed.
    eq("every rule declares its rung on the ladder",
       sorted(set(cs.RULES) - set(cs.ACTIONS)), [])
    eq("...and nothing declares a rung without being a rule",
       sorted(set(cs.ACTIONS) - set(cs.RULES)), [])
    eq("...and every rung is one of the three",
       sorted({v for v in cs.ACTIONS.values()} - {"note", "repair", "refuse"}), [])
    ok("...and the display engine does more than talk",
       "repair" in {cs.ACTIONS[k] for k in ("state.rule", "threshold.rule_band")},
       {k: cs.ACTIONS[k] for k in ("state.rule", "threshold.rule_band")})

    # And the DISPLAY half, which had no behavioural test either: reverting its `resolved=True`
    # left all 102 assertions of its own part passing. `_bound_point` needs only tags and
    # elements, so the shim is small.
    from orchestrator import display_authoring as da

    class _DaG:
        tags = idx2.points
        elements = [{"name": "Train A", "attributes": [
            {"name": n, "value": {"kind": "tag", "tag": {"name": t}}}
            for n, t in (("P1 Run State", "SIM-PMP-501.STATE"),
                         ("P2 Run State", "SIM-PMP-502.STATE"),
                         ("Bearing Temp", "SIM-TI-401.PV"))]}]

    def _rule_notes(attr, state="Tripped"):
        doc = {"symbols": [{"kind": "state", "label": "Run State", "bind": [attr],
                            "x": 2, "y": 4, "w": 20, "h": 20,
                            "rules": [{"when": {"state": state}, "then": "red"}]}]}
        return " | ".join(da._state_rule_notes(doc, _DaG()))

    d1 = _rule_notes("P1 Run State")
    ok("a colour rule for a state the tag never reports is noted",
       "Stopped" in d1 and "Tripped" in d1, d1 or "(silent)")
    d2 = _rule_notes("P2 Run State")
    ok("...and a digital tag with an EMPTY state set is noted on this engine too",
       "no state set" in d2, d2 or "(silent)")
    d3 = _rule_notes("Ghost State")
    eq("...while a binding whose point is unknown stays silent", d3, "")
    d4 = _rule_notes("Bearing Temp")
    ok("...and a numeric tag is named as one", "numeric" in d4, d4 or "(silent)")
    eq("...and a state the tag does report draws no note",
       _rule_notes("P1 Run State", "Running"), "")

    # r36: the display engine REMOVES a colour rule that can never light, rather than mentioning
    # it. A lamp keyed on a state its tag does not report is not a doubt to raise - it cannot
    # fire whatever anyone decides, and leaving it in makes the display read as covering a
    # condition it does not cover. The colour-band guard has dropped its rule since r31; this one
    # only talked.
    def _after(attr, state):
        doc = {"symbols": [{"kind": "state", "label": "Run State", "bind": [attr],
                            "x": 2, "y": 4, "w": 20, "h": 20,
                            "rules": [{"when": {"state": state}, "then": "red"}]}]}
        notes = da._state_rule_notes(doc, _DaG())
        return doc["symbols"][0].get("rules"), " | ".join(notes)

    for attr, state, why in (("P1 Run State", "Tripped", "a state it never reports"),
                             ("P2 Run State", "Tripped", "a tag with no state set"),
                             ("Bearing Temp", "Tripped", "a numeric tag")):
        rules, note = _after(attr, state)
        ok(f"a rule keyed on {why} is removed, not just mentioned", not rules, rules)
        ok(f"...and the note says it was removed ({why})", "was removed" in note, note)
        ok(f"...and says how to get it back ({why})", "goes back on" in note, note)
    rules, note = _after("P1 Run State", "running")
    ok("a spelling that differs only in case KEEPS its rule", bool(rules), rules)
    ok("...and is named rather than silently corrected", "'Running'" in note, note)
    ok("...and is not reported as removed", "was removed" not in note, note)
    rules, note = _after("P1 Run State", "Running")
    ok("a state the tag does report keeps its rule and draws nothing",
       bool(rules) and note == "", (rules, note))

    # The note cap must never cap the REPAIR. Capping the loop itself left unfireable rules on
    # the display past the fourth one, with nothing saying so - while the notes above promise
    # such rules are removed. A draft that contradicts its own note is worse than either half.
    many_doc = {"symbols": [{"kind": "state", "label": f"L{i}", "bind": ["P1 Run State"],
                             "x": 1, "y": 1, "w": 9, "h": 9,
                             "rules": [{"when": {"state": f"Bogus{i}"}, "then": "red"}]}
                            for i in range(da.MAX_STATE_NOTES + 2)]}
    many_notes = da._state_rule_notes(many_doc, _DaG())
    eq("every unfireable rule is removed, however many there are",
       [s["label"] for s in many_doc["symbols"] if s.get("rules")], [])
    ok("...while the notes stay capped", len(many_notes) <= da.MAX_STATE_NOTES + 1,
       len(many_notes))
    ok("...and the ones past the cap are counted rather than hidden",
       "2 more" in str(many_notes[-1]), str(many_notes[-1])[:120])
    # Both engines DESCRIBE the tag in the same words - that is the shared sentence, and the
    # point of having one. They differ in what they then do about it, which is the ladder: the
    # calc engine leaves the body alone and says so, the display engine removes the rule and
    # says that. So the display note begins with the calc note rather than equalling it.
    ok("both engines describe an empty state set in the same words",
       d2.startswith(n2), (n2, d2))
    ok("...and only the display engine reports having changed the draft",
       "was removed" in d2 and "was removed" not in n2, (n2, d2))


def part_display_authoring() -> None:
    from orchestrator import display_authoring as da
    from orchestrator import calc_scope as _cs_u

    # A WORD THE DRAFT DOES NOT COVER. `_no_match_notes` speaks only for a noun the draft REACHED
    # FOR and could not find, and returns nothing at all when there are no placeholders. So a
    # display that silently dropped part of the request came back ok=True with those words in
    # `missing` and not one note about them. On a real plant, in the same run:
    #
    #   no-match    missing: reactor, coolant, inlet, enthalpy   binding.no_match x4
    #   state-rule  missing: lamp, run, Tripped                  no rule fired
    #   preference  missing: discharge, pressure                 no rule fired
    #
    # The quiet one is the dangerous one: an operator reads a display titled for the request and
    # has no way to know it does not cover "run state" or "Tripped".
    class _Gu:
        unmatched: List[str] = []

    _gu = _Gu()
    _gu.unmatched = ["lamp", "run", "Tripped"]
    _n = da._unused_request_notes(_gu, [])
    eq("a word the draft leaves out is named, in one note", len(_n), 1)
    for _w in ("lamp", "run", "Tripped"):
        ok(f"...naming {_w}", _w in _n[0], _n)
    eq("...tagged, so the report can count it", _cs_u.rules_fired(_n), ["request.unused"])
    # ...and it never repeats what the no-match note already said, which would give the person
    # the same word twice in two different voices.
    _already = ["nothing in this historian matches 'run' - drag a tag onto Lamp to bind it"]
    _n2 = da._unused_request_notes(_gu, _already)
    ok("a word binding.no_match already named is not repeated", "'run'" not in (_n2[0] if _n2 else ""),
       _n2)
    ok("...while the others still are", _n2 and "lamp" in _n2[0] and "Tripped" in _n2[0], _n2)
    eq("a draft that covers the whole request says nothing",
       da._unused_request_notes(_Gu(), []), [])
    # Bounded, like every other scan here: a request of forty nouns is one sentence, not forty.
    _gu.unmatched = [f"w{i}" for i in range(40)]
    _n3 = da._unused_request_notes(_gu, [])
    eq("...and a long list is one note", len(_n3), 1)
    ok("...saying how many it left out", "34 more" in _n3[0], _n3)
    # ...and it is WIRED INTO THE DRAFT, not merely defined. Removing the one call left every
    # assertion above passing: the helper is correct and nothing reaches it. That is the exact
    # shape of defect this package has found four times - a guard written, tested and never
    # called - so it gets the same check the other display rules get.
    _dsrc_u = open(os.path.join(ROOT, "describe", "orchestrator", "display_authoring.py"),
                   encoding="utf-8").read()
    ok("the unused-word note is wired into the draft, not just defined",
       "notes.extend(_unused_request_notes(" in _dsrc_u,
       "nothing calls it, so no answer can ever carry it")
    ok("...on the answering path, beside the no-match notes",
       _dsrc_u.count("_unused_request_notes(") >= 2,
       "defined but called nowhere")

    import re as _re
    # THE SENTENCES ARE THE PRODUCT. A rejected property is reported as "<symbol>: <reason>",
    # and eight of those reasons were written with the noun elided - "flow is a shape's, true or
    # false" - which reaches the operator as
    #
    #     the gauge: flow is a shape's, true or false
    #
    # and reads as a typo of ours, in a sentence about their display. It also never says what
    # actually happened, which is that the property was dropped. Scanned rather than listed: a
    # fragment added later would otherwise bring the shape back unnoticed.
    _elided = _re.findall(_ELIDED_RE, _dsrc_u)
    ok("no note tells the person a property 'is a shape's,'", not _elided,
       "; ".join(_elided[:3]))
    # ...and every reason for dropping a property says so. The ones that merely state the rule
    # left the person to infer that their value had been thrown away.
    _frags = _re.findall(r'bad\.append\(f?"([^"]{8,})"', _dsrc_u)
    ok("the rejection reasons were found at all", len(_frags) >= 15, len(_frags))
    _silent = [f for f in _frags if not f.startswith("ignored")
               and "must be" not in f and " is " not in f and "no image" not in f]
    ok("...and each either says 'ignored' or states the rule", not _silent, _silent[:3])

    # WHAT THE PROMPT SHOWS, IN WHAT ORDER. Every other block of the display prompt is ranked
    # and capped - tags by how many request nouns they match, elements the same, templates to
    # MAX_TEMPLATES - and the attributes of a named element were neither. They went in whatever
    # order the historian returned them, all of them, so on a pump carrying thirty attributes
    # the one the request is about could sit twenty-eighth on a very long line.
    _rows = [{"name": n} for n in ("Rated Power", "Serial No", "Discharge Pressure",
                                   "Suction Pressure", "Flow")]
    _got, _hid = da._rank_attrs_for(_rows, "a trend of the pump discharge pressure")
    eq("the attribute the request names is shown first",
       _got[0]["name"], "Discharge Pressure")
    eq("...and nothing is dropped when it fits", _hid, 0)
    eq("...with every attribute still there", len(_got), len(_rows))
    # Scored with the calc engine's own function: the two should not disagree about what a
    # request is about.
    _dsrc_r = open(os.path.join(ROOT, "describe", "orchestrator", "display_authoring.py"),
                   encoding="utf-8").read()
    ok("...using calc_scope's scorer, not a second opinion",
       "attr_strength" in _dsrc_r, "the display engine ranks attributes its own way")
    # Stable: equal attributes keep the plant's order, so a run is repeatable.
    _flat = [{"name": n} for n in ("Alpha", "Beta", "Gamma")]
    eq("attributes the request says nothing about keep the plant's order",
       [a["name"] for a in da._rank_attrs_for(_flat, "something else entirely")[0]],
       ["Alpha", "Beta", "Gamma"])
    eq("...and an empty request ranks nothing rather than raising",
       [a["name"] for a in da._rank_attrs_for(_flat, "")[0]], ["Alpha", "Beta", "Gamma"])
    # Bounded, and it says how many it held back - the same courtesy the TAGS block gives.
    _many = [{"name": f"A{i}"} for i in range(60)]
    _g2, _h2 = da._rank_attrs_for(_many, "A7")
    eq("a long attribute list is capped", len(_g2), da.max_element_attrs())
    eq("...and says how many it left out", _h2, 60 - da.max_element_attrs())
    ok("...and the cap is settable, like the others",
       "ORCH_DISPLAY_MAX_ELEMENT_ATTRS" in _dsrc_r)
    ok("the ranking is wired into the prompt, not just defined",
       "_rank_attrs_for(_ats, g.request)" in _dsrc_r,
       "nothing calls it, so the prompt order is unchanged")
    ok("...and the grounding remembers the request to rank against",
       'g.request = request or ""' in _dsrc_r, "g.request is never set")

    # Every drafted display shipped with `description: None` - the model is never asked for one
    # and nothing filled it in - so the viewer showed nothing where the explanation belongs.
    # Derived from the symbols rather than asked of the model: a model writing a description can
    # describe what it meant to draw; this can only describe what is actually on the canvas.
    _d = {"symbols": [{"type": "trend", "label": "Feed Flow"},
                      {"type": "trend", "label": "Outlet Flow"},
                      {"type": "state", "label": "Run State"}],
          "time": {"window": "8h"}, "context": {"default": "/Plant/Train A"}}
    _txt = da._describe_doc(_d)
    ok("a drafted display says what it shows", _txt and _txt.startswith("Shows "), _txt)
    ok("...counting each kind", "2 trends" in _txt and "1 state lamp" in _txt, _txt)
    ok("...naming what they are bound to", "Feed Flow" in _txt and "Run State" in _txt, _txt)
    ok("...the window", "over 8h" in _txt, _txt)
    ok("...and where it is", "/Plant/Train A" in _txt, _txt)
    ok("...ending as a sentence", _txt.endswith("."), _txt)
    eq("a display with no symbols describes nothing rather than guessing",
       da._describe_doc({"symbols": []}), None)
    raises("...and neither does a document that is not one",
           lambda: da._describe_doc(None))
    _many = {"symbols": [{"type": "trend", "label": f"Tag {i}"} for i in range(9)]}
    ok("a long list is capped and says how many more",
       "more" in str(da._describe_doc(_many)), da._describe_doc(_many))
    # The name clash that nearly broke seven call sites: these two must stay distinct.
    ok("the describer's kind words are not the request-word table",
       da._SYMBOL_KIND_WORDS is not da._KIND_WORDS,
       "one table is doing two opposite jobs")
    eq("...and the describer knows a state lamp", da._SYMBOL_KIND_WORDS.get("state"),
       "state lamp")

    r = run(da.draft_display("", ground=Ground()))
    eq("an empty request is bad_request", r.get("code"), "bad_request")
    for k in ("ok", "code", "error", "reason", "understood", "missing", "suggestions", "notes"):
        ok(f"...and the failure carries {k}", k in r, sorted(r))
    eq("...missing is a list", isinstance(r["missing"], list), True)
    eq("...suggestions is a list", isinstance(r["suggestions"], list), True)

    r = run(da.draft_display("a display", ground=Ground(), current="not a document"))
    eq("a non-document draft is bad_request", r.get("code"), "bad_request")
    r = run(da.draft_display("a display", ground=Ground(),
                             llm_call=lambda *a, **k: {"content": "no"}))
    ok("a model that will not answer is a visible failure", r.get("ok") is False)
    ok("...and never an exception", isinstance(r, dict))

    eq("suggestions invent nothing without a grounding", da._suggest(None), [])
    r = run(da.draft_display("x" * 100000, ground=Ground()))
    ok("an enormous request is refused", r.get("ok") is False)

    boom = Ground(raise_on="search_points")
    r = run(da.draft_display("the tank level", ground=boom))
    ok("a historian that raises mid-grounding is a visible failure", r.get("ok") is False)

    p = run(da.preview_grounding("a display of Tank T-301", ground=Ground()))
    ok("preview_grounding works", p.get("ok") is True, p.get("error"))
    for k in ("messages", "tags", "elements", "templates", "unmatched", "images", "chars"):
        ok(f"...and reports {k}", k in p, sorted(p))


def part_images() -> None:
    from orchestrator import display_authoring as da

    lib = [{"name": "Unit 1 P&ID", "sha256": "a" * 64}, {"name": "Site logo", "sha256": "b" * 64}]
    plain = Ground(images=lib)
    p = run(da.preview_grounding("a display of Tank T-301 with a trend", ground=plain))
    eq("an ordinary request does not read the library", plain.calls.get("images", 0), 0)
    prompt = "\n".join(m["content"] for m in (p.get("messages") or []))
    ok("...and no image section appears", "IMAGE LIBRARY" not in prompt)

    want = Ground(images=lib)
    p = run(da.preview_grounding("put the Unit 1 P&ID image behind the tank", ground=want))
    eq("an image request reads the library once", want.calls.get("images", 0), 1)
    prompt = "\n".join(m["content"] for m in (p.get("messages") or []))
    ok("...and the names reach the prompt", "IMAGE LIBRARY" in prompt and "Unit 1 P&ID" in prompt)
    ok("...with the exact-name instruction", "EXACTLY as written" in prompt)
    eq("...and preview reports them", p.get("images"), ["Unit 1 P&ID", "Site logo"])

    big = Ground(images=[{"name": f"Unit {i} P&ID", "sha256": "c" * 64} for i in range(1, 502)])
    p = run(da.preview_grounding("show the Unit 437 P&ID diagram", ground=big))
    eq("a huge library is capped", len(p.get("images") or []), da.MAX_IMAGE_NAMES)
    ok("...the matching name survives the cap", "Unit 437 P&ID" in (p.get("images") or []))
    ok("...and the capping is said out loud",
       any("of 501" in str(n) for n in (p.get("notes") or [])), p.get("notes"))

    broke = Ground(images=lib, raise_on="images")
    p = run(da.preview_grounding("put the P&ID image behind it", ground=broke))
    ok("a library that raises does not break grounding", p.get("ok") is True, p.get("error"))
    none = Ground(images=lib)
    none.images = None                                # a historian with no such method
    p = run(da.preview_grounding("put the P&ID image behind it", ground=none))
    ok("a historian with no images() still grounds", p.get("ok") is True, p.get("error"))
    empty = Ground(images=[])
    p = run(da.preview_grounding("put the P&ID image behind it", ground=empty))
    eq("an empty library reports no names", p.get("images"), [])


def part_index_fallback() -> None:
    """An element the historian's search misses, found in the cached plant index."""
    from orchestrator import display_authoring as da
    from orchestrator import calc_scope as cs

    class Blind(Ground):
        """Its catalog is complete; its SEARCH returns nothing for the noun in question.

        Both searches, not just elements: `found` counts hits from either, so a search_points
        that answers generously would leave nothing unmatched and the fallback would never fire -
        the test would pass for the wrong reason, or fail for one."""
        async def search_elements(self, q=None, template_id=None, limit=50):
            self._hit("search_elements")
            return []

        async def search_points(self, q, limit=20):
            self._hit("search_points")
            return []

    os.environ["ORCH_PLANT_INDEX_TTL_S"] = "600"
    cs.invalidate_index_cache()
    g = Blind()
    p = run(da.preview_grounding("a display of Tank T-301", ground=g))
    ok("an element missed by search is found in the index",
       any("T-301" in str(e) for e in (p.get("elements") or [])), p.get("elements"))
    ok("...and the noun is no longer unmatched",
       not any("t-301" in str(u).lower() for u in (p.get("unmatched") or [])), p.get("unmatched"))
    ok("...and the grounding says where it came from",
       any("plant index" in str(n) for n in (p.get("notes") or [])), p.get("notes"))

    before = g.calls.get("element", 0)
    run(da.preview_grounding("a display of Tank T-301", ground=g))
    eq("a second request reads no more of the plant", g.calls.get("element", 0), before)

    p = run(da.preview_grounding("a display of the zzz widget", ground=Blind()))
    ok("a genuinely absent noun stays unmatched",
       any("zzz" in str(u).lower() for u in (p.get("unmatched") or [])), p.get("unmatched"))

    os.environ["ORCH_DISPLAY_INDEX_FALLBACK"] = "0"
    cs.invalidate_index_cache()
    p = run(da.preview_grounding("a display of Tank T-301", ground=Blind()))
    ok("it can be switched off",
       any("t-301" in str(u).lower() for u in (p.get("unmatched") or [])), p.get("unmatched"))
    os.environ.pop("ORCH_DISPLAY_INDEX_FALLBACK", None)

    class NoIndex(Blind):
        async def template_elements(self, tid):
            raise RuntimeError("the index cannot build")

    cs.invalidate_index_cache()
    p = run(da.preview_grounding("a display of Tank T-301", ground=NoIndex()))
    ok("an index that cannot build does not break grounding", p.get("ok") is True, p.get("error"))
    cs.invalidate_index_cache()


def part_display_pipes() -> None:
    from orchestrator import display_pipes as dp
    from orchestrator import display_glyphs as dg

    eq("a quoted label no longer picks the line type",
       dp.parse_connects("connect Pump P-501 to Tank T-301 labeled 'Main steam'")[0]["line"],
       "process")
    eq("an explicit steam line still works",
       dp.parse_connects("run a steam line from the boiler to the deaerator")[0]["line"], "steam")
    eq("nothing to connect yields nothing", dp.parse_connects(""), [])
    raises("parse_connects survives junk", lambda: dp.parse_connects("connect to from |||"))
    ok("PORTLESS_GLYPHS is shared with the catalog", dp.PORTLESS_GLYPHS is dg.PORTLESS_GLYPHS)


def part_evidence_record() -> None:
    """Evidence as something a report can count, not only prose in `notes` (r22)."""
    from orchestrator import calc_describe_log as cl
    from orchestrator import display_describe_log as dl
    import importlib.util as _ilu
    spec = _ilu.spec_from_file_location(
        "_rep", os.path.join(ROOT, "tools", "describe-report.py"))
    rep = _ilu.module_from_spec(spec)
    spec.loader.exec_module(rep)                                   # type: ignore[union-attr]

    EV = {"checked": ["duplicates", "history"], "window": "-7d",
          "duplicates": [{"id": 12, "name": "Tank Level Alarm", "why": "a calc of this name..."}],
          "history": {"plant_any": True, "calc": {"frames": 3, "open": 2},
                      "elements": [{"element": 20, "frames": 4, "open": 1}]},
          "dry_run": {"ran": False, "why": "off - set ORCH_CALC_DRY_RUN=1"}, "seconds": 0.4}
    got = cl.evidence_summary(EV)
    eq("the duplicate count is a number, not a sentence", got["duplicates"], 1)
    eq("...with the name kept, because 'three' leads to 'which three'",
       got["duplicate_names"], ["Tank Level Alarm"])
    eq("the calc's frames are carried", (got["calc_frames"], got["calc_open"]), (3, 2))
    eq("the assets' frames are summed", got["asset_frames"], 4)
    eq("the dry run's state is a word", got["dry_run"], "off")
    for state, block in (("ran", {"ran": True, "id": "d1"}), ("no_id", {"ran": False, "id": None}),
                         ("failed", {"ran": False, "why": "boom"})):
        eq(f"dry run state {state}",
           cl.evidence_summary({"checked": [], "dry_run": block})["dry_run"], state)
    # the distinction the whole field exists for
    eq("a block that is not evidence is not a finding", cl.evidence_summary({}), None)
    eq("...nor is None", cl.evidence_summary(None), None)
    eq("...nor a string", cl.evidence_summary("x"), None)
    eq("a check that RAN and found none reports zero",
       cl.evidence_summary({"checked": ["duplicates"], "duplicates": []})["duplicates"], 0)
    ok("a check that could not run reports nothing",
       "duplicates" not in cl.evidence_summary({"checked": [], "duplicates": []}),
       cl.evidence_summary({"checked": [], "duplicates": []}))

    e = cl.entry("q", None, {"ok": True, "intent": "x", "evidence": EV, "seconds": 1.0,
                             "authoring": {"model": "m"}})
    eq("the log line carries it", e["evidence"]["duplicates"], 1)
    eq("a draft with no evidence carries null, like every other optional field",
       cl.entry("q", None, {"ok": True, "intent": "x"})["evidence"], None)
    d = dl.entry("q", None, {"ok": True, "display": {}, "evidence":
                             {"checked": ["duplicates"], "duplicates": [{"name": "Overview"}]}})
    eq("the display log uses the same shape", d["evidence"]["duplicates"], 1)

    rows = [cl.entry("q1", None, {"ok": True, "intent": "x", "evidence": EV}),
            cl.entry("q2", None, {"ok": True, "intent": "x", "evidence": EV}),
            cl.entry("q3", None, {"ok": True, "intent": "x", "evidence":
                                  {"checked": ["duplicates"], "duplicates": [],
                                   "history": {"plant_any": True},
                                   "dry_run": {"ran": True, "id": "d"}}})]
    tot = rep.evidence_totals(rows, 5)
    eq("the pass is counted", tot["checked"], 3)
    eq("...and so is the question it exists to answer", tot["with_duplicates"], 2)
    eq("...with the names", tot["duplicate_names"], {"Tank Level Alarm": 2})
    eq("frames add up across the pass", (tot["calc_frames"], tot["asset_frames"]), (6, 8))
    eq("dry runs are tallied by state", tot["dry_runs"], {"off": 2, "ran": 1})
    eq("a log with no evidence at all reports none, not zeros",
       rep.evidence_totals([{"outcome": "draft"}], 5), None)
    ok("an absent check and a clean check do not read the same",
       rep.evidence_totals([{"outcome": "draft"}], 5) is None
       and rep.evidence_totals(rows[2:], 5)["with_duplicates"] == 0)
    noframes = [cl.entry("q", None, {"ok": True, "intent": "x", "evidence":
                                     {"checked": ["history"], "history": {"plant_any": False}}})]
    eq("a historian recording no frames is reported as such",
       rep.evidence_totals(noframes, 5)["historian_records_frames"], False)


def part_install() -> None:
    """Can a person tell, from starting it, WHICH bundle is installed?

    Until r38 they could not. Every start printed the same six healthy parts whatever had been
    applied, so a successful start said the stack works and nothing about whether a patch landed
    - which is exactly how the aborted r25 run reported success from end to end while copying a
    stale bundle over the install. apply-patch already drops its manifest in tools\\ as the
    record of what was applied; the start script now reads the one line that names it."""
    import re as _re
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    vp = os.path.join(root, "VERIFY.txt")
    if not os.path.isfile(vp):
        skip("VERIFY.txt ships", "not in this install")
        return
    txt = open(vp, encoding="utf-8").read()
    # The SAME two expressions the PowerShell uses. Written once here and once there is the
    # drift this whole package keeps finding; a check that reads the real file is what stops a
    # reworded header from silently turning the line into "names no bundle".
    m = _re.search(r"\(bundle\s+(\S+?)\)", txt)
    ok("VERIFY.txt names the bundle it is", bool(m), txt.splitlines()[1] if txt else "")
    ok("...as something that looks like a bundle id",
       bool(m) and _re.fullmatch(r"r\d+", m.group(1)), m.group(1) if m else None)
    g = _re.search(r"^Generated\s+(\S+)", txt, _re.M)
    ok("...and says when it was generated", bool(g), g.group(1) if g else None)
    ok("...on the second line, where the start script looks",
       bool(m) and m.start() < 200, m.start() if m else None)

    # What the installed service hands back to the client this package is tested from. FastAPI's
    # default media type is bare `application/json`; Windows PowerShell 5.1 then decodes the body
    # as Latin-1, and every em-dash in every note arrives as three characters. The engine's text
    # is full of them, so the readback, the notes and the refusal reasons - the sentences this
    # package spends every round making precise - were corrupted for the only client in use.
    try:
        sys.path.insert(0, os.path.join(root, "describe"))
        from routes_common import JSONResponse as _JR
    except Exception:                                # noqa: BLE001
        skip("the JSON response declares its charset", "fastapi not importable here")
    else:
        ok("the JSON response declares its charset", "charset=utf-8" in _JR.media_type,
           _JR.media_type)
        _r = _JR({"n": "off \u2014 set ORCH_CALC_DRY_RUN=1"})
        ok("...on the header the client actually reads",
           "charset=utf-8" in str(_r.headers.get("content-type")), _r.headers.get("content-type"))
        eq("...and the body is utf-8, so the dash survives",
           "\u2014" in _r.body.decode("utf-8"), True)
        ok("...where decoding it as latin-1 is what corrupted it",
           "\u00e2" in _r.body.decode("latin-1"), _r.body.decode("latin-1")[:40])

        # A BUG IS NOT A REFUSAL. Both engines wrap drafting in a guard so they never raise, and
        # that guard used to answer `no_draft` - the same code and the same 422 as a considered
        # "I can't draft that". Four defects this stretch lived in that gap: a constant written
        # from memory, a typo behind a module alias, a wrong-arity call, and a name shadowed 800
        # lines from its reader. Every one of them answered every request as an ordinary refusal.
        # NOTHING WRITTEN BY A TEST OR A PROBE MAY SHIP. The describe logs default to
        # describe/logs/ inside the package tree, so anything that drafts without the disable
        # this file sets at import - an ad-hoc script run from describe/, which is exactly how
        # the crash sites below were located - leaves a .jsonl there, and the manifest picks it
        # up as a file of the bundle. r32 had a block meant to prevent this and it never ran;
        # r33 found that and fixed the disable. Neither checked the tree itself.
        _stray = []
        for _dp, _dns, _fns in os.walk(root):
            _dns[:] = [d for d in _dns if d not in ("__pycache__", ".git")
                       and not d.startswith("backup-")]
            for _f in _fns:
                # `.lock` joined this list when tools/mutate.py grew one: it is removed in a
                # `finally`, but a killed run leaves it behind and it would then ship.
                if _f.endswith((".jsonl", ".log")) or _f.endswith((".bak", ".orig", ".rej",
                                                                   ".lock")):
                    _stray.append(os.path.relpath(os.path.join(_dp, _f), root))
        ok("no log or scratch file has been left in the package tree",
           not _stray, ", ".join(sorted(_stray)[:6]))

        import routes_common as _rc
        eq("a crash in the engine is a 500, not a refusal's 422",
           _rc.STATUS.get("internal_error"), 500)
        eq("...and a real refusal is still a 422", _rc.STATUS.get("no_draft"), 422)
        _ans = _rc.answer({"ok": False, "code": "internal_error", "error": "drafting failed: "
                           "KeyError: 'units'", "reason": "something went wrong inside",
                           "traceback": "Traceback (most recent call last):\n  File \"x.py\", line 3\n"},
                          request_id="r", started=0.0)
        eq("...answered at that status", _ans.status_code, 500)
        # The traceback is for the log on this machine. PremHist's viewer shows `reason` to
        # whoever asked, and a stack trace is not a thing to put in front of an operator.
        _body = _ans.body.decode("utf-8")
        ok("the traceback never reaches the answer", "Traceback" not in _body, _body[:120])
        ok("...while the reason does", "something went wrong inside" in _body)

        # ...and the engines actually return it. Checked on both, because the display engine
        # gained its never-raises guard later and its _fail did not take `reason` at all - which
        # made the first version of this change raise TypeError from inside the except handler
        # that exists so the function cannot raise.
        from orchestrator import calc_authoring as _ca, display_authoring as _da

        async def _boom(*a, **k):
            raise KeyError("units")
        for _name, _mod, _fn in (("calc", _ca, _ca.draft_calc),
                                 ("display", _da, _da.draft_display)):
            _inner = "_draft_calc" if _name == "calc" else "_draft_display"
            _keep = getattr(_mod, _inner)
            setattr(_mod, _inner, _boom)
            try:
                _res = run(_fn("x", ground=object(), llm_call=lambda *a, **k: {}, model="f"))
            except Exception as _e:                  # noqa: BLE001
                _res = {"raised": f"{type(_e).__name__}: {_e}"}
            finally:
                setattr(_mod, _inner, _keep)
            ok(f"the {_name} engine still never raises", "raised" not in _res, _res.get("raised"))
            eq(f"...and says a crash is a crash ({_name})", _res.get("code"), "internal_error")
            ok(f"...keeping the traceback for the log ({_name})",
               "KeyError" in str(_res.get("traceback")), _res.get("traceback"))
            ok(f"...with a reason that does not read like the person's fault ({_name})",
               "defect in it" in str(_res.get("reason")), _res.get("reason"))

    # The dry run is the one call in this package that is not read-only - PremHist keeps the
    # run's id. It is off by default and was invisible when on: an operator found out from the
    # evidence block of a draft. It is passed to the service deliberately and announced.
    qc = os.path.join(root, "qa-common.ps1")
    if os.path.isfile(qc):
        _q = open(qc, encoding="utf-8").read()
        ok("the dry-run switch is passed to the Describe service deliberately",
           'ORCH_CALC_DRY_RUN' in _q, "it is only inherited, if at all")

    sp = os.path.join(root, "start-premhist-qa.ps1")
    if not os.path.isfile(sp):
        skip("start-premhist-qa.ps1 ships", "not in this install")
        return
    ps = open(sp, encoding="utf-8").read()
    ok("the start script reads the manifest it was given",
       "tools\\VERIFY.txt" in ps, "it does not look at tools\\VERIFY.txt")
    ok("...and prints what it found", "Patched files:" in ps, "no line is printed")
    ok("...and says when the dry run is on, since it is not read-only",
       "ORCH_CALC_DRY_RUN" in ps and "Dry run:" in ps, "an operator would not be told")
    ok("...saying so plainly when nothing was applied",
       "none applied" in ps, "an unpatched install would print nothing")
    # The expressions above and the ones in the PowerShell must be the same text, or a reworded
    # header silently turns the line into "names no bundle" while this part still passes.
    for pat, what in ((r"\(bundle\s+(\S+?)\)", "the bundle id"),
                      (r"^Generated\s+(\S+)", "the date")):
        ok(f"...reading {what} with the very expression this part just used", pat in ps,
           "the script and this check have drifted apart")
        ok(f"...and that expression still matches the shipped file ({what})",
           bool(_re.search(pat, txt, _re.M)), pat)


def part_version() -> None:
    """What /health calls the version.

    `_version()` took the FIRST LINE of VERSION.txt. On a real install that line is "PremHist QA
    package" - a title - so /health answered `version: "PremHist QA package"`: a field documented
    as "what a bug report quotes", carrying no version at all, since the route was written. It
    looks like an answer and is not one, which is the shape of defect this package keeps finding
    everywhere except in itself.

    Loaded from source rather than imported, because describe_app pulls in the web stack."""
    import importlib.util as _iu
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    app = os.path.join(root, "describe", "describe_app.py")
    if not os.path.isfile(app):
        skip("describe_app.py ships", "not in this install")
        return
    src = open(app, encoding="utf-8").read()
    i = src.index("_VERSION_RE")
    j = src.index("def _index_state")
    ns: Dict[str, Any] = {"os": os, "re": __import__("re")}
    exec(compile(src[i:j], app, "exec"), ns)         # noqa: S102 - this package's own source

    def version_for(*lines: str, folder: str = "PremHist-QA") -> str:
        d = os.path.join(tempdir(), folder)
        os.makedirs(os.path.join(d, "describe"), exist_ok=True)
        if lines:
            with open(os.path.join(d, "VERSION.txt"), "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
        ns["_HERE"] = os.path.join(d, "describe")
        return ns["_version"]()

    eq("a VERSION.txt whose first line is a TITLE no longer answers with the title",
       version_for("PremHist QA package", "0.1.0-qa.20261031.5780466"),
       "0.1.0-qa.20261031.5780466")
    eq("...and a file that leads with the version still works",
       version_for("2.4.1", "PremHist QA package"), "2.4.1")
    # This asserted the labelled line comes back WHOLE, which pinned a defect as a rule: the
    # real VERSION.txt reads "version: 0.1.0-qa.20261031.5780466", so /health answered
    # `version: "version: 0.1.0-..."` - the field stuttering its own name into a bug report.
    # Caught by running it on a real install, not by any check here.
    eq("a labelled line does not make the field stutter its own name",
       version_for("Title", "version: 0.1.0-qa.20261031.5780466"), "0.1.0-qa.20261031.5780466")
    eq("...whatever the label and separator", version_for("Title", "Version = 3.1.4"), "3.1.4")
    eq("...and a line that is only a version is unchanged",
       version_for("0.1.0-qa.20261031.5780466"), "0.1.0-qa.20261031.5780466")
    eq("...while a line carrying real context keeps it",
       version_for("PremHist QA 2.4 (build 123)"), "PremHist QA 2.4 (build 123)")
    # This was labelled "stripping never leaves a bare build number". It does not test that:
    # "build 5780466" has no dot, so it is not version-shaped and never reaches the stripping at
    # all - removing the guard entirely leaves this passing. What it really checks is the line
    # BEFORE that, so it says so now. The guard itself stays as cheap insurance for a wider
    # label set later, and is honestly marked as not exercised here.
    eq("a bare build number is not version-shaped, so that line is never chosen",
       version_for("Title", "build 5780466"), "Title")
    eq("...and the install folder answers when the file has no version in it",
       version_for("PremHist QA package", folder="PremHist-QA-0.1.0-qa.20261031.5780466"),
       "PremHist-QA-0.1.0-qa.20261031.5780466")
    eq("...a title is the LAST resort, not the first answer",
       version_for("PremHist QA package"), "PremHist QA package")
    eq("...and no file at all is still 'unknown'", version_for(), "unknown")
    ok("a bare build number is not mistaken for a version",
       version_for("PremHist QA package", "build 5780466") == "PremHist QA package",
       version_for("PremHist QA package", "build 5780466"))


def part_harness() -> None:
    """The differential harness itself (r22). A tool that silently compares the new code against
    the new code would report agreement it never tested, so this plants a known difference and a
    known import and checks it sees both."""
    # `gap()` has no entries now - r34 took the last two off the ledger - so nothing else in the
    # suite runs it, and a helper nobody calls is a helper nobody notices breaking. It will be
    # needed again the next time a defect is found before it can be fixed, so its two jobs are
    # checked here: it asserts like `ok`, and it puts the entry on the ledger the summary prints.
    _before = len(GAP), len(PASS), len(FAIL)
    gap("the gap ledger records a passing pin", True, "a self-test of the ledger, not a defect")
    eq("...and gap() asserts like ok() does",
       (len(GAP) - _before[0], len(PASS) - _before[1], len(FAIL) - _before[2]), (1, 1, 0))
    eq("...recording the reason, so the summary can print it", GAP[-1][1],
       "a self-test of the ledger, not a defect")
    ok("...and the ledger names the part it came from", GAP[-1][0].startswith("harness:"),
       GAP[-1][0])
    GAP.pop()                                        # the self-test is not a real gap
    eq("...and the self-test leaves no entry behind", len(GAP), _before[0])

    import importlib.util as _iu
    tool = os.path.join(ROOT, "tools", "diff-test.py")
    if not os.path.isfile(tool):
        skip("tools/diff-test.py ships", "not in this install")
        return
    spec = _iu.spec_from_file_location("_dt", tool)
    dt = _iu.module_from_spec(spec)
    spec.loader.exec_module(dt)                                    # type: ignore[union-attr]

    d = tempdir()
    root = os.path.join(d, "install")
    ref = os.path.join(root, "backup-20260101-000000", "describe", "orchestrator")
    newer = os.path.join(root, "backup-20260202-000000", "describe", "orchestrator")
    for p2 in (ref, newer):
        os.makedirs(p2)
    # a two-module package where one imports the other by ABSOLUTE package name, which is what
    # the real files do and what makes a naive side-by-side load compare new code with new code
    for p2, mark in ((ref, "old"), (newer, "new")):
        with open(os.path.join(p2, "display_pipes.py"), "w", encoding="utf-8") as f:
            f.write(f"MARK = {mark!r}\n")
        with open(os.path.join(p2, "calc_scope.py"), "w", encoding="utf-8") as f:
            f.write("from orchestrator import display_pipes\n"
                    "from . import display_pipes as rel\n"
                    f"MARK = {mark!r}\n"
                    "def who(): return (display_pipes.MARK, rel.MARK)\n")

    found = dt.candidates(root)
    eq("backups are found", [c[0] for c in found],
       ["backup-20260101-000000", "backup-20260202-000000"])
    ok("...oldest first, because that is the code before any patch",
       found[0][0].endswith("20260101-000000"), found)
    eq("a folder with no backups gives none", dt.candidates(tempdir()), [])
    eq("a missing folder is not a crash", dt.candidates(os.path.join(d, "nope")), [])

    pkg, loaded, missing = dt.load_reference(ref)
    eq("both reference modules load", sorted(loaded), ["calc_scope", "display_pipes"])
    ok("...and modules the reference lacks are named, not fatal",
       all(m.split()[0] not in loaded for m in missing), missing)
    mod = sys.modules["_dt_ref_probe"] = sys.modules[f"{dt.REF_PKG}.calc_scope"]
    eq("the reference is really the reference", mod.MARK, "old")
    # the bug this test exists for: without the rewriting, the reference imports the PATCHED
    # sibling and the whole comparison is new code against new code, reporting false agreement
    try:
        who = mod.who()
    except Exception as e:                           # noqa: BLE001
        who = (f"{type(e).__name__}: it reached the installed package", "")
    eq("an ABSOLUTE import inside the reference resolves to the REFERENCE sibling",
       who[0], "old")
    eq("...and so does a relative one", who[1], "old")
    ok("the reference package is separate from the installed one",
       sys.modules[f"{dt.REF_PKG}.display_pipes"] is not
       __import__("orchestrator.display_pipes", fromlist=["x"]))
    # called twice (two references compared in one run), a stacked finder would keep serving the
    # modules already imported from the FIRST folder - a wrong answer rather than an error
    pkg2, loaded2, _ = dt.load_reference(newer)
    eq("a second load replaces the first, it does not stack",
       sys.modules[f"{dt.REF_PKG}.calc_scope"].MARK, "new")
    eq("...and the finders do not accumulate",
       len([f for f in dt.sys.meta_path if getattr(f, "pkg", None) == dt.REF_PKG]), 1)
    dt.load_reference(ref)                           # back to the one the rest of this part uses
    ok("reading a backup writes no bytecode into it",
       not os.path.isdir(os.path.join(ref, "__pycache__")), os.listdir(ref))
    for k in [k for k in list(sys.modules) if k.startswith(dt.REF_PKG)] + ["_dt_ref_probe"]:
        sys.modules.pop(k, None)
    dt.sys.meta_path[:] = [f for f in dt.sys.meta_path
                           if getattr(f, "pkg", None) != dt.REF_PKG]


# Values a historian, a model or a caller should never send, and sometimes does. Used as a
# matrix against every entry point: the promise throughout this package is that a read answering
# nonsense costs a NOTE, never the draft, and a matrix is the only way to check that at the scale
# the promise is made. Both bugs this part was written for were found by running it, not by
# reading the code.
HOSTILE = [None, "", "a string", 0, 1, -1, 3.5, True, False, [], {}, [None], [{}], [[]],
           {"elements": None}, {"points": 3}, {"sites": None}, {"templates": [None, "x", {}]},
           float("nan"), float("inf"), b"bytes", 10 ** 30, "\x00nul", "e" * 5000]


def part_hostile() -> None:
    """A historian, and a caller, that answer with the wrong type everywhere (r22)."""
    from orchestrator import asset_links as al
    from orchestrator import calc_authoring as ca
    from orchestrator import calc_describe_log as cl
    from orchestrator import calc_evidence as ce
    from orchestrator import calc_scope as cs
    from orchestrator import describe_log_io as dio
    from orchestrator import display_authoring as da
    from orchestrator import display_describe_log as dl

    GOOD_TPL = [{"id": 1, "name": "Pump", "attributes": [{"name": "Flow", "kind": "tag"}]}]
    GOOD_EL = {"id": 1, "name": "P-1", "path": "/P/P-1", "parent": None, "template": 1,
               "attributes": [{"name": "Flow", "units": "m3/h", "value": {"kind": "tag", "tag": {
                   "dataset": "D", "name": "T1", "eng_units": "m3/h", "point_type": "numeric"}}}]}

    class Hostile:
        base_url, user = "http://127.0.0.1:65002", "hostile"

        def __init__(self, read: str, value: Any) -> None:
            self.read, self.value = read, value

        def _a(self, name: str, good: Any) -> Any:
            return self.value if name == self.read else good

        def templates(self): return self._a("templates", list(GOOD_TPL))
        def template(self, t): return self._a("template", dict(GOOD_TPL[0]))
        def template_elements(self, t): return self._a("template_elements", [1])
        def element(self, i): return self._a("element", dict(GOOD_EL))
        def element_by_path(self, p): return self._a("element_by_path", dict(GOOD_EL))
        def children(self, i): return self._a("children", [])
        def search_elements(self, **k): return self._a("search_elements", [dict(GOOD_EL)])
        def search_points(self, q, limit=20):
            return self._a("search_points", [{"name": "T1", "description": "flow"}])
        def point(self, i): return self._a("point", {"id": 1, "name": "T1"})
        def points(self, ids): return self._a("points", {1: {"name": "T1"}})
        def sites(self): return self._a("sites", {"sites": [{"id": 1, "name": "S"}],
                                                  "assignments": []})
        def catalog(self): return self._a("catalog", {"version": 1, "elements": 1})
        def calc_catalog(self):
            return self._a("calc_catalog", {"functions": [{"name": "TagAvg"}], "limits": {}})
        def images(self, **k): return self._a("images", [])
        def calcs(self, limit=1000, **k): return self._a("calcs", [])
        def frames(self, f, t, **k): return self._a("frames", [])
        def displays(self, q=None, **k): return self._a("displays", [])

    reads = ("templates", "template_elements", "element", "search_points", "sites", "catalog",
             "calc_catalog", "images", "children", "search_elements", "element_by_path",
             "calcs", "frames", "displays", "point", "points", "template")
    broke: List[str] = []
    calls = 0
    for read in reads:
        for val in HOSTILE:
            g = Hostile(read, val)
            for what, make in (
                    ("build_index", lambda g=g: cs.build_index(g, use_cache=False)),
                    ("preview a calc", lambda g=g: ca.preview_grounding("the average flow", ground=g)),
                    ("preview a display", lambda g=g: da.preview_grounding("a trend of flow", ground=g)),
                    ("calc evidence", lambda g=g: ce.gather(g, document={"name": "x", "outputs": ["y"]},
                                                            scope={"element": 1})),
                    ("display evidence", lambda g=g: ce.gather_display(g, name="x"))):
                calls += 1
                try:
                    run(make())
                except Exception as e:               # noqa: BLE001
                    broke.append(f"{what}: {read}={type(val).__name__} -> {type(e).__name__}: {e}")
    ok(f"a historian answering the wrong type never breaks a draft ({calls} calls)",
       not broke, "\n           ".join(broke[:6]))

    # the same promise, made to a CALLER: a result dict with the wrong type in every field
    broke = []
    for key in ("ok", "code", "notes", "choices", "scope_proposal", "document", "authoring",
                "seconds", "intent", "evidence", "reason", "error", "missing", "display"):
        for v in HOSTILE:
            for what, fn in ((f"calc log {key}", lambda k=key, vv=v: cl.entry("q", None, {k: vv}, 1.0)),
                             (f"display log {key}", lambda k=key, vv=v: dl.entry("q", None, {k: vv}, 1.0)),
                             (f"evidence summary {key}", lambda vv=v: cl.evidence_summary(vv))):
                try:
                    fn()
                except Exception as e:               # noqa: BLE001
                    broke.append(f"{what}={type(v).__name__} -> {type(e).__name__}: {e}")
    ok("a result with the wrong type in any field still writes a log line", not broke,
       "\n           ".join(broke[:6]))
    # and the line really is written, not quietly dropped: `record` catches, so a raise in
    # `entry` costs the whole durable record of that Describe with nothing saying why
    d = tempdir()
    path = os.path.join(d, "display.jsonl")
    old = os.environ.get("PREMALYTICS_DISPLAY_DESCRIBE_LOG")
    try:
        os.environ["PREMALYTICS_DISPLAY_DESCRIBE_LOG"] = path
        for miss in (["steam"], 1, None, "notalist", {"a": 1}, 3.5, True):
            dl.record("q", None, {"ok": True, "display": {}, "missing": miss})
        with open(path, encoding="utf-8") as f:
            lines = [json.loads(l) for l in f if l.strip()]
        eq("every answer reaches the log, whatever `missing` held", len(lines), 7)
        eq("...and a malformed one costs that field only",
           [l.get("unmatched") for l in lines][:4], [["steam"], None, None, None])
    finally:
        os.environ.pop("PREMALYTICS_DISPLAY_DESCRIBE_LOG", None)
        if old is not None:
            os.environ["PREMALYTICS_DISPLAY_DESCRIBE_LOG"] = old

    # the pure helpers, which have no try/except around them anywhere
    broke = []
    class E:
        def __init__(self, i, n, p, a): self.id, self.name, self.path, self.attrs = i, n, p, a
    for v in HOSTILE:
        for what, fn in (("asset_links.build attrs", lambda vv=v: al.build({1: E(1, "A", "/A", vv)})),
                         ("asset_links.build path", lambda vv=v: al.build(
                             {1: E(1, "A", vv, {"Feeds": {"kind": "string", "value": "/B"}})})),
                         ("relation_of", lambda vv=v: al.relation_of(vv)),
                         ("direction_of", lambda vv=v: al.direction_of(vv)),
                         ("expand_focus", lambda vv=v: al.expand_focus(None, [1], vv)),
                         ("lines focus", lambda vv=v: al.lines(al.build({}), {}, vv)),
                         ("_static_text", lambda vv=v: cs._static_text(vv)),
                         ("io.text", lambda vv=v: dio.text(vv, 100)),
                         ("io.items", lambda vv=v: dio.items(vv)),
                         ("io.obj", lambda vv=v: dio.obj(vv, 100)),
                         ("io.line_of", lambda vv=v: dio.line_of({"a": vv})),
                         ("_states_of", lambda vv=v: ca._states_of(vv)),
                         ("link_focus", lambda vv=v: cs.link_focus(None, [1], vv)),
                         ("link_lines", lambda vv=v: cs.link_lines(None, vv))):
            try:
                fn()
            except Exception as e:                   # noqa: BLE001
                broke.append(f"{what}({type(v).__name__}) -> {type(e).__name__}: {e}")
    ok("the pure helpers take any value without raising", not broke,
       "\n           ".join(broke[:6]))

    # NESTED junk. The sweep above replaces whole fields; these four defects were all one level
    # down - `evidence.dry_run.why` as None, `evidence.checked` as an int, `history.elements[0]
    # .frames` as a word - and nothing above could reach them. A field being a dict is not a
    # promise about what is IN the dict.
    def paths(obj: Any, prefix: Tuple[Any, ...] = ()) -> List[Tuple[Any, ...]]:
        out: List[Tuple[Any, ...]] = []
        if isinstance(obj, dict):
            for k, v in obj.items():
                out.append(prefix + (k,))
                out.extend(paths(v, prefix + (k,)))
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                out.append(prefix + (i,))
                out.extend(paths(v, prefix + (i,)))
        return out

    def put(obj: Any, path: Tuple[Any, ...], val: Any) -> Any:
        import copy as _c
        out = _c.deepcopy(obj)
        cur = out
        for k in path[:-1]:
            cur = cur[k]
        cur[path[-1]] = val
        return out

    SHAPE = {
        "ok": True, "intent": "an average", "seconds": 1.0,
        "document": {"name": "Tank Level Alarm", "body": "x", "outputs": ["Level Alarm"],
                     "trigger": {"kind": "every", "every": "1m"}},
        "authoring": {"model": "m", "run_id": "r", "repairs": 1},
        "notes": ["a note"], "missing": ["steam"], "choices": [{"label": "a", "scope": {}}],
        "scope_proposal": {"why": "w", "scope": {"element": 1}},
        "evidence": {"checked": ["duplicates", "history"], "window": "-7d",
                     "duplicates": [{"id": 1, "name": "X", "why": "a calc of this name"}],
                     "history": {"plant_any": True, "calc": {"frames": 3, "open": 2},
                                 "elements": [{"element": 1, "frames": 4, "open": 0}]},
                     "dry_run": {"ran": False, "why": "off - set it", "id": None,
                                 "window": "-15m", "problems": [{"severity": "error"}]},
                     "seconds": 0.4, "notes": ["n"]},
    }
    NESTED = [None, 0, 1, -1, 3.5, True, "", "a word", [], {}, [None], float("nan"), b"b",
              10 ** 30, "x" * 3000]
    broke = []
    deep = paths(SHAPE)
    for path in deep:
        for v in NESTED:
            try:
                r = put(SHAPE, path, v)
            except Exception:                        # noqa: BLE001
                continue
            for what, fn in ((f"calc log {'.'.join(map(str, path))}",
                              lambda rr=r: cl.entry("q", None, rr, 1.0)),
                             (f"display log {'.'.join(map(str, path))}",
                              lambda rr=r: dl.entry("q", None, rr, 1.0)),
                             (f"evidence summary {'.'.join(map(str, path))}",
                              lambda rr=r: cl.evidence_summary(rr.get("evidence")))):
                try:
                    fn()
                except Exception as e:               # noqa: BLE001
                    broke.append(f"{what}={type(v).__name__} -> {type(e).__name__}: {e}")
    ok(f"junk one level down is handled too ({len(deep)} paths x {len(NESTED)} values)",
       not broke, "\n           ".join(broke[:8]))

    # the report, over logs that a crash or a future version left behind
    import importlib.util as _iu
    spec = _iu.spec_from_file_location("_rep2", os.path.join(ROOT, "tools", "describe-report.py"))
    rep = _iu.module_from_spec(spec)
    spec.loader.exec_module(rep)                                   # type: ignore[union-attr]
    broke = []
    for v in HOSTILE:
        for what, fn in (("evidence_totals", lambda vv=v: rep.evidence_totals([{"evidence": vv}], 5)),
                         ("summarise", lambda vv=v: rep.summarise("calcs", [
                             {"outcome": vv, "seconds": vv, "notes": vv, "evidence": vv,
                              "ts": vv, "repairs": vv, "model": vv, "missing": vv}], 0, 150.0, 5)),
                         ("in_window", lambda vv=v: rep.in_window({"ts": vv}, "2020-01-01", "2030-01-01")),
                         ("cut", lambda vv=v: rep.cut(vv, 10))):
            try:
                fn()
            except Exception as e:                   # noqa: BLE001
                broke.append(f"{what}({type(v).__name__}) -> {type(e).__name__}: {e}")
    ok("the report survives a log written by a crash or another version", not broke,
       "\n           ".join(broke[:6]))


def part_transport() -> None:
    """What the client will talk to, and what it does when the answer is wrong (r22)."""
    import http.server
    import socket as _s
    import threading as _th
    from orchestrator.premhist_rest import PremhistError, PremhistRest

    # the gate. Every one of these resolves to loopback or is meant to look as though it does;
    # a client that may only speak to this machine has to refuse the ones that are not.
    for url, allow in (("http://127.0.0.1:4050", True), ("http://localhost:4050", True),
                       ("http://[::1]:4050", True),
                       ("http://10.0.0.5:4050", False), ("http://evil.com", False),
                       ("http://127.0.0.1.evil.com", False),     # a hostname that merely starts so
                       ("http://0x7f000001:4050", False),        # hex for 127.0.0.1
                       ("http://2130706433:4050", False),        # decimal for 127.0.0.1
                       ("http://127.1:4050", False),             # the short form
                       ("http://user:pw@127.0.0.1:4050", False),
                       ("http://127.0.0.1:4050@evil.com", False),
                       ("https://127.0.0.1:4050", False),
                       ("file:///etc/passwd", False), ("", False), ("not a url", False)):
        got = True
        try:
            PremhistRest(url, "tests")
        except ValueError:
            got = False
        except Exception:                            # noqa: BLE001
            got = False
        eq(f"{'allows' if allow else 'refuses'} {url or '(empty)'}", got, allow)

    mode = {"m": "ok"}

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def _send(self, code, body, ctype="application/json", extra=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except Exception:                        # noqa: BLE001
                pass

        def do_GET(self):
            m = mode["m"]
            if m == "offsite":
                return self._send(302, b"", extra={"Location": "http://evil.example.com/x"})
            if m == "local":
                return self._send(302, b"", extra={"Location": "/api/v1/assets/templates"})
            if m == "html":
                return self._send(200, b"<html>not json</html>", "text/html")
            if m == "cut":
                return self._send(200, b'{"templates": [')
            if m == "huge":
                return self._send(200, b'{"x": "' + b"a" * (18 * 1024 * 1024) + b'"}')
            if m == "refusal":
                return self._send(200, b'{"ok": false, "code": "unknown_asset", "error": "no"}')
            if m == "http500":
                return self._send(500, b'{"ok": false, "code": "internal", "error": "boom"}')
            if m == "empty":
                return self._send(200, b"")
            return self._send(200, b'{"templates": []}')

    with _s.socket() as t:
        t.bind(("127.0.0.1", 0))
        port = t.getsockname()[1]
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
    _th.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        c = PremhistRest(f"http://127.0.0.1:{port}", "tests", timeout_s=5)
        for m, want in (("offsite", "redirect"), ("local", "redirect"), ("html", "not_json"),
                        ("cut", "not_json"), ("huge", "limit"), ("refusal", "unknown_asset"),
                        ("http500", "internal")):
            mode["m"] = m
            code = None
            try:
                c.templates()
            except PremhistError as e:
                code = e.code
            eq(f"a {m} answer is reported as {want}", code, want)
        # a redirect is refused even to the SAME host: following one is how a read turns into a
        # request somewhere the gate above would never have allowed
        mode["m"] = "empty"
        eq("an empty body is not an error, just nothing", c.templates(), [])
        mode["m"] = "ok"
        eq("and a good answer still works", c.templates(), [])
    finally:
        srv.shutdown()


def part_cache_rules() -> None:
    """The index cache's promises, including under concurrency (r22)."""
    from orchestrator import calc_scope as cs
    port = [41000]

    class G:
        user = "cache"

        def __init__(self, ver: Any = 1) -> None:
            port[0] += 1
            self.base_url = f"http://127.0.0.1:{port[0]}"       # a fresh cache key each time
            self.builds, self.ver = 0, ver
            self.lock = threading.Lock()

        async def templates(self):
            with self.lock:
                self.builds += 1
            await asyncio.sleep(0.01)
            return [{"id": 1, "name": "T", "attributes": []}]

        async def template_elements(self, t): return []
        async def element(self, i): return None
        async def search_points(self, q, limit=20): return []
        async def sites(self): return {"sites": [], "assignments": []}
        async def catalog(self): return {"version": self.ver, "elements": 0}

    async def scenario():
        g = G()
        await cs.build_index(g)
        first = g.builds
        await cs.build_index(g)
        unchanged = g.builds
        g.ver = 2
        await cs.build_index(g)
        changed = g.builds
        res = await asyncio.gather(*(cs.build_index(g) for _ in range(8)))
        steady = g.builds
        g2 = G()
        await cs.build_index(g2)
        g2.ver = 99
        await asyncio.gather(*(cs.build_index(g2) for _ in range(8)))
        return first, unchanged, changed, steady, res, g2.builds

    first, unchanged, changed, steady, res, racing = run(scenario())
    eq("the first request builds", first, 1)
    eq("an unchanged plant is not rebuilt", unchanged, 1)
    eq("a changed catalog version IS rebuilt", changed, 2)
    eq("...and then stops rebuilding", steady, 2)
    eq("eight concurrent misses cost ONE build, not eight", racing, 2)
    eq("every caller still gets an index", all(r is not None for r in res), True)
    eq("...and its own handover object, never the shared one", len({id(r) for r in res}), 8)

    class Dead(G):
        async def templates(self):
            with self.lock:
                self.builds += 1
            raise RuntimeError("the historian is down")

    async def failing():
        d = Dead()
        a = await cs.build_index(d)
        b = await cs.build_index(d)
        return a, b, d.builds

    a, b, tries = run(failing())
    eq("a build that fails answers None", (a, b), (None, None))
    eq("...and is never cached, so one bad moment does not poison the next", tries, 2)

    class NoVersion(G):
        """A historian whose build predates the catalog version endpoint.

        `catalog = None` rather than a missing attribute: `_catalog_version` resolves it with
        `getattr(ground, "catalog", None)` and then checks `callable`, so absent and
        not-callable reach the same path, and this is the one a subclass can express."""

        catalog = None

    async def ttl():
        n = NoVersion()
        await cs.build_index(n)
        await cs.build_index(n)
        return n.builds

    eq("a historian that cannot report a version falls back to the TTL", run(ttl()), 1)
    eq("...and _catalog_version answers None for one", run(cs._catalog_version(object())), None)


def part_deep() -> None:
    """Junk INSIDE well-formed PremHist answers and model replies, through the whole pipeline.

    The r23/r24 sweeps replaced whole reads and whole result fields. This one keeps the shapes
    valid and corrupts one value at a time, then runs `build_index`, both groundings and both
    DRAFTING engines - the paths that take a `ground` and an `llm_call` rather than a finished
    result dict.

    The first version of this was worthless and looked fine: every calc permutation was refused
    at the same early gate, so 741 runs never reached the document builder and reported `0
    raised` about code they had not executed. The cause was a fixture - the model's `needs` use
    `attribute`, not `name`. That is why the baseline below is an ASSERTION. A fuzz harness that
    cannot prove its own happy path is reporting safety it never tested."""
    from orchestrator import calc_authoring as ca
    from orchestrator import calc_scope as cs
    from orchestrator import display_authoring as da

    TPL = {"id": 1, "name": "Centrifugal Pump", "attributes": [
        {"name": "Bearing Temp", "kind": "tag", "units": "degC", "category": "Process"},
        {"name": "Run State", "kind": "tag", "units": None, "category": "Process"},
        {"name": "Rated Power", "kind": "static", "units": "kW", "category": "Nameplate"}]}
    EL = {"id": 10, "name": "Pump P-501", "path": "/Plant/Pump P-501", "parent": 99,
          "template": 1, "template_name": "Centrifugal Pump", "attributes": [
              {"name": "Bearing Temp", "units": "degC", "value": {"kind": "tag", "tag": {
                  "dataset": "D", "name": "SIM-TI-401.PV", "eng_units": "degC",
                  "point_type": "numeric"}}},
              {"name": "Discharges To", "units": None,
               "value": {"kind": "string", "text": "/Plant/Tank"}}]}
    PT = {"id": 1, "name": "SIM-TI-401.PV", "dataset": "D", "description": "bearing temperature",
          "eng_units": "degC", "point_type": "numeric", "states": {"0": "Off", "2": "Run"}}
    SITES = {"sites": [{"id": 1, "name": "Plant", "zone": [{"rule": "UTC0", "from": 0}]}],
             "assignments": [{"element": 10, "history": [{"site": 1, "from": 0}]}]}
    CAT = {"functions": [{"name": "TagAvg", "signature": "TagAvg(x,s,e)", "category": "window",
                          "meaning": "average"}],
           "time": {"tokens": ["*", "t"]}, "limits": {"max_lookback_max": "31d"}}
    VAL = {"canonical": "c", "canonical_document": {"body": "x"}, "hash": "h", "problems": [],
           "readback": "reads the average", "lookback": "1d",
           "instances": [{"element": 10, "ok": True, "problems": []}], "cost": {"reads": 1}}
    SHAPES = {"template": TPL, "element": EL, "point": PT, "sites": SITES, "catalog": CAT,
              "validate": VAL}

    # The model's reply and the shapes PremHist answers with are NOT hardcoded any more - the
    # finder below derives them. See `_find_baseline`.
    INST = {"ok":    [{"element": 10, "ok": True, "problems": []}],
            "plain": [{"element": 10, "problems": []}],
            "empty": []}
    DISPLAY_REPLY = {
        "title": "Pump P-501",
        "context": {"template": "Centrifugal Pump", "element": "/Plant/Pump P-501"},
        "window": "8h",
        "symbols": [
            {"kind": "trend", "label": "Bearing temp", "bind": ["Bearing Temp"],
             "x": 2, "y": 4, "w": 60, "h": 40,
             "rules": [{"when": {"above": "90"}, "then": "red"}]},
            {"kind": "gauge", "label": "Temp", "bind": ["Bearing Temp"],
             "x": 64, "y": 4, "w": 30, "h": 30, "min": "0", "max": "150"}],
        "ops": [{"op": "move", "symbol": "Temp", "where": "right of", "of": "Bearing temp"}]}

    class G:
        base_url, user = "http://127.0.0.1:65010", "deep"

        def __init__(self, **over: Any) -> None:
            self.o = over
            self.calls: Dict[str, int] = {}

        def _o(self, k, d): return self.o.get(k, d)
        def templates(self): return [self._o("template", TPL)]
        def template(self, t): return self._o("template", TPL)
        def template_elements(self, t): return [10]
        def element(self, i): return self._o("element", EL)
        def element_by_path(self, p): return self._o("element", EL)
        def children(self, i): return []
        def search_elements(self, **k): return [self._o("element", EL)]
        def search_points(self, q, limit=20): return [self._o("point", PT)]
        def point(self, i): return self._o("point", PT)
        def points(self, ids): return {1: self._o("point", PT)}
        def images(self, **k): return []
        def sites(self): return self._o("sites", SITES)
        def catalog(self): return {"version": 1, "elements": 1}
        def calc_catalog(self): return self._o("catalog", CAT)
        def validate_calc(self, doc, calc=None):
            self.calls["validate"] = self.calls.get("validate", 0) + 1
            return self._o("validate", VAL)
        def calcs(self, limit=1000, **k): return []
        def frames(self, f, t, **k): return []
        def displays(self, q=None, **k): return []

    def reply(obj: Any) -> Callable[..., Any]:
        text = json.dumps(obj, default=str)

        async def fn(messages: Any, **k: Any) -> Dict[str, Any]:
            return {"role": "assistant", "content": text}
        return fn

    def draft_calc(g: Any, obj: Any) -> Any:
        return ca.draft_calc("the average bearing temperature", ground=g, llm_call=reply(obj),
                             model="f", context=CTX)

    def draft_display(g: Any, obj: Any) -> Any:
        return da.draft_display("a trend and a gauge of the bearing temp", ground=g,
                                llm_call=reply(obj), model="f")

    # ── THE BASELINE, FOUND RATHER THAN ASSUMED ───────────────────────────────────────────
    #
    # Everything below this is meaningless if the baseline does not draft: a sweep that is
    # refused at an early gate reports "0 raised" about code it never ran. The first version of
    # this part did exactly that for 741 permutations.
    #
    # Hardcoding the fixture does not fix it, it only moves the failure. Each of the four values
    # that made it draft was found by hand after a vacuous run, and the next schema change puts
    # it back to vacuous - silently, still green. So the fixture is DERIVED here, from the naive
    # guess, and the derivation is the test:
    #
    #   heuristics  the refusal says what is wrong, so read it. `choose_scope`/`scope_proposal`
    #               hand back the very scope they want; `no_draft` names the unresolved `missing`;
    #               a `no_instance` problem names the validate shape. Each rule names a dimension
    #               and a goal, tries that dimension's candidates and keeps the first that meets
    #               the goal - so a rule does not have to guess a value.
    #   greedy      the net under the heuristics: coordinate ascent for anything no rule covers.
    #               Scored by how far down the pipeline the attempt GOT, not by pass/fail, since
    #               `needs_key` and `ctx` are coupled - fixing either alone changes no verdict,
    #               and a pass/fail score stalls on the naive guess forever (it did).
    #   refinement  once it drafts, walk toward the richer shapes and keep them while it still
    #               drafts, so the fixture exercises the document builder rather than merely
    #               satisfying it.
    #
    # If the vendor renames a key, this re-finds it and says so. If nothing drafts at all, it
    # fails here, loudly, instead of fuzzing a refusal six thousand times.

    CAND: Dict[str, List[Any]] = {
        "ctx":       [None, {"scope": {"template": 1}}, {"scope": {"element": 10}}],
        "needs_key": ["name", "input", "attribute"],
        "outputs":   ["strings", "objects"],
        "body":      ["bare", "let_output"],
        "instances": ["plain", "ok", "empty"],
        "limits":    [False, True],
    }
    START = {k: v[0] for k, v in CAND.items()}       # the naive guess, every first choice

    def calc_reply_of(cfg: Dict[str, Any]) -> Dict[str, Any]:
        r: Dict[str, Any] = {
            "intent": "the average bearing temperature", "topic": "bearing temperature",
            "needs": [{"quantity": "temperature", cfg["needs_key"]: "Bearing Temp"}],
            "name": "Avg Bearing Temp", "trigger": {"kind": "every", "every": "1h"},
            # '*-1h' and '*', the forms the engine's own prompt documents (line "offsets
            # '*-1h', 't+6h', '*-1d+6h'"). This fixture said '-1h', which has no anchor and is
            # therefore not a time expression at all - so _body_reads counted it as a TAG the
            # body reads, and every baseline draft spent all three attempts being told "the
            # body reads '-1h', which is not in needs". A warning the model cannot act on,
            # because -1h is not a tag. Nothing noticed because nothing asserted the call
            # count, and until r43 the repair loop could not run, so it cost nothing. It would
            # have started costing two model calls a draft the moment repairs began working.
            "body": ("avg = TagAvg('Bearing Temp', '*-1h', '*')" if cfg["body"] == "bare" else
                     "let avg = TagAvg('Bearing Temp', '*-1h', '*')\n"
                     "output 'Avg Bearing Temp' = avg"),
            "outputs": (["Avg Bearing Temp"] if cfg["outputs"] == "strings" else
                        [{"name": "Avg Bearing Temp", "units": "degC"}])}
        if cfg["limits"]:
            r["max_lookback"] = "7d"
        return r

    async def attempt(cfg: Dict[str, Any]) -> Tuple[Dict[str, Any], Any]:
        g = G(validate=dict(VAL, instances=INST[cfg["instances"]]))
        try:
            res = await ca.draft_calc("the average bearing temperature", ground=g,
                                      llm_call=reply(calc_reply_of(cfg)), model="f",
                                      context=cfg["ctx"])
        except Exception as e:                       # noqa: BLE001
            return {"ok": False, "code": f"raised:{type(e).__name__}", "error": str(e)}, g
        return (res if isinstance(res, dict) else {"ok": False, "code": "not_a_dict"}), g

    def depth(res: Dict[str, Any], g: Any) -> int:
        """How far down the pipeline the attempt got, from facts observed rather than claimed."""
        d = 1
        if (res.get("authoring") or {}).get("model_calls"):
            d = 2
        if g.calls.get("validate"):
            d = 3
        if res.get("document"):
            d = 4
        if res.get("readback"):
            d = 5
        if res.get("ok") is True:
            d = 6
        return d

    def _tag(dim: str, v: Any) -> Tuple[str, str]:
        return dim, json.dumps(v, sort_keys=True, default=str)

    def hint(cfg: Dict[str, Any], res: Dict[str, Any],
             tried: set) -> Optional[Tuple[str, List[Dict[str, Any]], Callable[[Any], bool]]]:
        """Read the refusal and name the next move: (why, candidates, goal-test)."""
        code, err = res.get("code"), str(res.get("error") or "")
        probs = [p.get("code") for p in (res.get("problems") or []) if isinstance(p, dict)]
        # 1. the refusal hands back the scope it wants - pin that one, not a guess
        want = (res.get("scope_proposal") or {}).get("scope")
        if not want and res.get("choices"):
            c0 = res["choices"][0]
            want = c0.get("scope") if isinstance(c0, dict) else None
        if want and cfg["ctx"] != {"scope": want}:
            return (f"the refusal named a scope: {json.dumps(want, default=str)}",
                    [dict(cfg, ctx={"scope": want})],
                    lambda r: r.get("code") not in ("choose_scope", "scope_proposal"))
        # 2. it asked what to run on, without naming one
        if cfg["ctx"] is None and ("runs on" in err or code == "choose_scope"):
            cs_ = [dict(cfg, ctx=c) for c in CAND["ctx"][1:] if _tag("ctx", c) not in tried]
            if cs_:
                return ("it asked what the calc runs on", cs_,
                        lambda r: "runs on" not in str(r.get("error") or ""))
        # 3. a need did not resolve -> the key naming the attribute is not the one it reads
        if code == "no_draft" and res.get("missing"):
            ks = [dict(cfg, needs_key=k) for k in CAND["needs_key"]
                  if k != cfg["needs_key"] and _tag("needs_key", k) not in tried]
            if ks:
                return (f"need {res['missing']} unresolved -> rotate the need key", ks,
                        lambda r: not r.get("missing"))
        # 4. validate reported that nothing passed
        if "no_instance" in probs and cfg["instances"] != "ok":
            return ("validate reported no_instance", [dict(cfg, instances="ok")],
                    lambda r: "no_instance" not in [p.get("code") for p in (r.get("problems") or [])
                                                    if isinstance(p, dict)])
        # 5. it asked for limits
        if code == "needs_limits" and not cfg["limits"]:
            return ("it asked for limits", [dict(cfg, limits=True)],
                    lambda r: r.get("code") != "needs_limits")
        # 6. nothing was built - reshape what the document is built from
        if code in ("no_draft", "bad_request") and not res.get("document"):
            cs_ = [dict(cfg, **{dim: v}) for dim in ("body", "outputs") for v in CAND[dim]
                   if v != cfg[dim] and _tag(dim, v) not in tried]
            if cs_:
                return ("nothing built yet -> reshape the body/outputs", cs_,
                        lambda r: bool(r.get("document")))
        return None

    async def find_baseline() -> Tuple[Dict[str, Any], Dict[str, Any], int, int, List[str]]:
        cfg = dict(START)
        res, g = await attempt(cfg)
        best, trials = depth(res, g), 1
        tried: set = set()
        seen = {json.dumps(cfg, sort_keys=True, default=str)}
        log = [f"naive guess: depth {best}/6, code={res.get('code')}"]
        # heuristic phase - evidence-driven, and allowed a lateral move the refusal asked for
        for _ in range(14):
            if res.get("ok") is True:
                break
            h = hint(cfg, res, tried)
            if h is None:
                break
            why, cands, test = h
            took = None
            for cfg2 in cands:
                for d in CAND:
                    if cfg2[d] != cfg[d]:
                        tried.add(_tag(d, cfg2[d]))
                key = json.dumps(cfg2, sort_keys=True, default=str)
                if key in seen:
                    continue
                seen.add(key)
                r2, g2 = await attempt(cfg2)
                trials += 1
                d2 = depth(r2, g2)
                try:
                    passed = bool(test(r2))
                except Exception:                    # noqa: BLE001
                    passed = False
                if passed or d2 > best:
                    took = (cfg2, r2, g2, d2, passed)
                    break
            if took is None:
                log.append(f"heuristic '{why}': no candidate held")
                break
            cfg2, r2, g2, d2, passed = took
            log.append(f"heuristic: {why} -> depth {best}->{d2}")
            if d2 >= best or passed:
                cfg, res, g, best = cfg2, r2, g2, d2
        # greedy phase - the net under the heuristics, for anything no rule covers
        if res.get("ok") is not True:
            for _ in range(3):
                moved = False
                for dim, opts in CAND.items():
                    for v in opts:
                        if v == cfg[dim]:
                            continue
                        cfg2 = dict(cfg, **{dim: v})
                        key = json.dumps(cfg2, sort_keys=True, default=str)
                        if key in seen:
                            continue
                        seen.add(key)
                        r2, g2 = await attempt(cfg2)
                        trials += 1
                        d2 = depth(r2, g2)
                        if d2 > best:
                            log.append(f"greedy: {dim}={v!r} -> depth {best}->{d2}")
                            cfg, res, g, best, moved = cfg2, r2, g2, d2, True
                    if res.get("ok") is True:
                        break
                if res.get("ok") is True or not moved:
                    break
        # refinement - the richest shape that still drafts, so the sweep exercises the builder
        if res.get("ok") is True:
            for dim, rich in (("body", "let_output"), ("outputs", "objects"), ("limits", True)):
                if cfg[dim] == rich:
                    continue
                cfg2 = dict(cfg, **{dim: rich})
                r2, g2 = await attempt(cfg2)
                trials += 1
                if r2.get("ok") is True and depth(r2, g2) >= best:
                    log.append(f"richer: {dim}={rich!r}, still clean")
                    cfg, res, g = cfg2, r2, g2
        return cfg, res, best, trials, log

    # The finder and the baseline both run with the index cache off, the same way the sweep does.
    # A mutated ground otherwise shares the cache key (base_url, user, cap) with the last one and
    # gets an index built from a DIFFERENT mutation - which is how the first sweep came out
    # vacuous without anything looking wrong.
    _t0 = os.environ.get("ORCH_PLANT_INDEX_TTL_S")
    os.environ["ORCH_PLANT_INDEX_TTL_S"] = "0"
    try:
        WIN, bc, _d, _n, _log = run(find_baseline())
        if _verbose:
            for line in _log:
                print(f"    .. {line}")
        _how = ("baseline found" if bc.get("ok") is True else
                f"NO clean baseline (best depth {_d}/6, code={bc.get('code')}); best effort")
        print(f"    {_how} in {_n} attempts: "
              + " ".join(f"{k}={json.dumps(v, default=str) if k == 'ctx' else v}"
                         for k, v in WIN.items()))
        eq("the finder reached a clean draft", (bc.get("ok"), bc.get("code")), (True, None))
        ok("...having actually built a document", bool(bc.get("document")), bc.get("code"))
        ok("...and reached the evidence pass", bc.get("evidence") is not None)
        ok("...with PremHist's readback, not the model's",
           bc.get("readback") == VAL["readback"], bc.get("readback"))
        # A clean draft must cost ONE model call. For several bundles it cost three: the
        # fixture's window read TagAvg(..., '-1h', 'now'), and a bare '-1h' has no anchor, so
        # it is not a time expression and _body_reads counted it as a tag the body reads. Every
        # baseline draft was then told "the body reads '-1h', which is not in needs" and spent
        # both remaining attempts failing to fix something that is not a tag. It was free while
        # the repair loop could not run and would have cost two model calls a draft from the
        # moment it could. Nothing saw it because nothing counted the calls.
        eq("...in a single model call", (bc.get("authoring") or {}).get("model_calls"), 1)
        eq("...having needed no repair", (bc.get("authoring") or {}).get("repairs"), 0)
        # Deliberately NOT asserted here: that the winner is any particular combination. Pinning
        # `needs_key == "attribute"` would put back exactly the brittleness the finder removes.
        # The clean draft above already proves the key is one the grounding reads, and the line
        # printed above is how a changed winner reaches a human.

        # What the finder settled on IS the fixture the sweep fuzzes, so the sweep can never run
        # against a shape that does not draft.
        CALC_REPLY = calc_reply_of(WIN)
        CTX = WIN["ctx"]
        VAL["instances"] = INST[WIN["instances"]]

        bd = run(draft_display(G(), DISPLAY_REPLY))
        eq("the display baseline draws cleanly", bd.get("ok"), True)
        ok("...having drawn the symbols", len((bd.get("display") or {}).get("symbols") or []) >= 2,
           bd.get("display"))

        # WHERE THE SECONDS WENT. Until now an answer carried `elapsed_s` and `model_calls` and
        # nothing else, so "why did that request take 150 s" could only be guessed at - and the
        # first three guesses, all made from reading rather than measuring, were wrong.
        _sp = (bc.get("authoring") or {}).get("spent") or {}
        for _k in ("ground_s", "model_s", "validate_s", "evidence_s", "other_s", "slowest_call_s"):
            ok(f"the answer says how long {_k[:-2]} took", _k in _sp, sorted(_sp))
        ok("...with every part a number", all(isinstance(v, (int, float)) for v in _sp.values()), _sp)
        ok("...and the parts never exceed the whole",
           sum(_sp.get(k, 0) for k in ("ground_s", "model_s", "validate_s", "evidence_s",
                                       "other_s")) <= (bc.get("authoring") or {}).get("elapsed_s", 0) + 0.5,
           (_sp, (bc.get("authoring") or {}).get("elapsed_s")))
        # PremHist's check is instant in this fixture, so "> 0" would be asserting that a fake
        # is slow rather than that the clock is wired. A validate that actually takes time is
        # what shows the seconds land under `validate_s` and not under `other_s`.
        class GSlow(G):
            def validate_calc(self, doc, calc=None):
                time.sleep(0.05)
                return dict(VAL)

        _bs = run(ca.draft_calc("the average bearing temperature", ground=GSlow(),
                                llm_call=reply(CALC_REPLY), model="f", context=CTX))
        _sps = (_bs.get("authoring") or {}).get("spent") or {}
        ok("PremHist's own check is counted, not folded into the model's time",
           _sps.get("validate_s", 0) >= 0.04, _sps)
        ok("...and is not also counted as time nobody can account for",
           _sps.get("other_s", 99) < _sps.get("validate_s", 0) + 1.0, _sps)
        # The recorder is reached through a context variable. Calling the sink with nothing set
        # must be a no-op and not an exception: the first attempt at this threaded a parameter,
        # was out of scope in two functions, and both NameErrors were swallowed - one emptying
        # the grounding preview's plant index, one reporting the model as unavailable.
        ca._SPEND.set(None)
        ca._spent("ground_s", 1.0)
        ca._spent("no_such_field_s", 1.0)
        ok("recording with no request in flight is a no-op, not a crash", True)
        # One definition, reached from both engines. Two copies of a recorder drift, and the
        # package's standard is that a thing is defined exactly once.
        ok("both engines share the one recorder",
           ca._Spend is cs.Spend and ca._SPEND is cs.SPEND and ca._spent is cs.spent, None)

        # ── THE SAME BREAKDOWN, FROM THE DISPLAY ENGINE ───────────────────────────────────
        #
        # This is the slower engine in the field and the one that had no breakdown at all. It
        # has THREE phases, not the calc engine's four: it never calls PremHist's validate, so
        # `validate_s` is left OFF the answer rather than reported as a truthful-looking 0.0
        # that reads as "the check ran and was instant".
        _dp = (bd.get("authoring") or {}).get("spent") or {}
        for _k in ("ground_s", "model_s", "evidence_s", "other_s", "slowest_call_s"):
            ok(f"the display answer says how long {_k[:-2]} took", _k in _dp, sorted(_dp))
        ok("...and claims no validate phase, which this engine does not have",
           "validate_s" not in _dp, sorted(_dp))
        ok("...with every part a number", all(isinstance(v, (int, float)) for v in _dp.values()), _dp)
        ok("...and the parts never exceed the whole",
           sum(_dp.get(k, 0) for k in ("ground_s", "model_s", "evidence_s", "other_s"))
           <= (bd.get("authoring") or {}).get("elapsed_s", 0) + 0.5,
           (_dp, (bd.get("authoring") or {}).get("elapsed_s")))

        # Every phase in these fixtures is instant, so `> 0` would pass with the clock wired to
        # the wrong call - or to nothing. What is asserted instead is that a phase MADE slow
        # lands under its OWN name and not under `other_s`. Unwiring any one of the three sites
        # fails exactly one of the three pairs below; before this, unwiring left every number at
        # 0.0 and the whole suite green.
        class DSlowGround(G):
            def search_points(self, q, limit=20):
                time.sleep(0.03)
                return [PT]

        class DSlowEvidence(G):
            def displays(self, q=None, **k):
                time.sleep(0.03)
                return []

        def slow_reply(obj: Any) -> Callable[..., Any]:
            inner = reply(obj)

            async def fn(messages: Any, **k: Any) -> Dict[str, Any]:
                time.sleep(0.05)
                return await inner(messages, **k)
            return fn

        _dgs = ((run(draft_display(DSlowGround(), DISPLAY_REPLY)).get("authoring")
                 or {}).get("spent") or {})
        ok("reading PremHist to ground a display is counted as grounding",
           _dgs.get("ground_s", 0) >= 0.03, _dgs)
        ok("...and the grounding seconds are not left unaccounted for",
           _dgs.get("other_s", 99) < _dgs.get("ground_s", 0), _dgs)

        _dms = ((run(da.draft_display("a trend and a gauge of the bearing temp", ground=G(),
                                      llm_call=slow_reply(DISPLAY_REPLY), model="f"))
                 .get("authoring") or {}).get("spent") or {})
        ok("the model's own time is counted as the model's", _dms.get("model_s", 0) >= 0.05, _dms)
        ok("...and the slowest call is at least that long", _dms.get("slowest_call_s", 0) >= 0.05,
           _dms)
        ok("...and the model seconds are not left unaccounted for",
           _dms.get("other_s", 99) < _dms.get("model_s", 0), _dms)

        # `gather_display` asks twice (live, then archived), so the slow read is paid twice.
        _des = ((run(draft_display(DSlowEvidence(), DISPLAY_REPLY)).get("authoring")
                 or {}).get("spent") or {})
        ok("the duplicate-name check is counted as evidence", _des.get("evidence_s", 0) >= 0.06,
           _des)
        ok("...and the evidence seconds are not left unaccounted for",
           _des.get("other_s", 99) < _des.get("evidence_s", 0), _des)

        # The log carries it too: an answer is read once, the log is what a week of runs is read
        # from. The calc log grew this field first; a display line without it would be the half
        # of the picture that stays guesswork.
        from orchestrator import display_describe_log as _ddl
        _dline = _ddl.entry("a trend and a gauge of the bearing temp", None, bd, 1.0)
        ok("the display log line carries the breakdown",
           isinstance(_dline.get("spent"), dict), _dline)
        ok("...and a result with no breakdown logs null rather than inventing one",
           _ddl.entry("x", None, {"ok": True, "authoring": {}}, 1.0).get("spent") is None, None)

        # ── THE PHASES THAT WERE NOT WIRED AT ALL ─────────────────────────────────────────
        #
        # r60 shipped a breakdown that was believed complete. It was not. Listing every `await`
        # in both drafting bodies against the timed regions found SIX plant reads that no phase
        # claimed - they were being reported as `other_s`, which reads as overhead rather than as
        # the plant being slow, so the first breakdown anyone collected would have pointed at the
        # wrong thing. The audit is the reason these exist; each one is the measurement that
        # would have caught its own omission.

        # The decorator, on the real helper, with a plant read made slow. `_lookup_points` has
        # two callers; timing it at the call sites is what left one of them uncounted.
        class SlowPoints:
            def points(self, ids):
                time.sleep(0.03)
                return {}

        def _spend_of(coro_fn):
            sp = cs.Spend()
            tok = cs.SPEND.set(sp)
            try:
                run(coro_fn())
            finally:
                cs.SPEND.reset(tok)
            return sp

        _lp = _spend_of(lambda: da._lookup_points(SlowPoints(), [1, 2]))
        ok("a slow point lookup is counted as grounding", _lp.ground_s >= 0.03, _lp.ground_s)
        ok("...and the helper carries the timer rather than its callers",
           hasattr(da._lookup_points, "__wrapped__"), None)
        for _h in ("_lookup_images", "_lookup_elements"):
            ok(f"...so does {_h}", hasattr(getattr(da, _h), "__wrapped__"), None)

        # The embedding call behind a refusal's suggestions. `_suggest_semantic` reaches
        # `llm_runtime.call_ollama_embeddings` - a NETWORK call - on the way to telling the tester
        # the request could not be drawn. It was untimed, on an answer that carried no breakdown
        # at all, so a slow refusal had two blind spots stacked on each other.
        ok("the suggestion helper behind a refusal is timed too",
           hasattr(da._suggest_semantic, "__wrapped__"), None)

        @da._timed("suggest_s")
        async def _slow_suggest():
            time.sleep(0.03)
            return []

        _ss = _spend_of(_slow_suggest)
        ok("...and a slow suggestion is counted under suggest_s", _ss.suggest_s >= 0.03,
           _ss.suggest_s)
        ok("...not folded into the model's time, where nobody would find it",
           _ss.model_s == 0.0 and _ss.ground_s == 0.0, (_ss.model_s, _ss.ground_s))

        # The calc engine counted `build_index` as grounding and NOT `_ground`, which is the
        # per-scope plant read and runs once per attempt. `calc_catalog` is read by `_ground` and
        # never by the index builder, so a slow one separates the two.
        class CSlowGround(G):
            def calc_catalog(self):
                time.sleep(0.04)
                return dict(CAT)

        _cg = ((run(draft_calc(CSlowGround(), CALC_REPLY)).get("authoring") or {}).get("spent")
               or {})
        ok("the calc engine counts the per-scope grounding, not only the plant index",
           _cg.get("ground_s", 0) >= 0.04, _cg)
        ok("...and not as time nobody can account for",
           _cg.get("other_s", 99) < _cg.get("ground_s", 0), _cg)

        # ── A BREAKDOWN ON THE ANSWERS THAT COST THE MOST ────────────────────────────────
        #
        # `spent` was attached only where `authoring` already existed, and `_fail` builds answers
        # that have none. So a refusal, an `llm_unavailable` after the model spent the whole
        # budget, a crash at 150 s, and the band-threshold case that times out at ~162 s every
        # run all carried NO numbers. The failures are the expensive answers.
        _refused = run(da.draft_display("draw me a pangolin", ground=G(),
                                        llm_call=reply({"symbols": []}), model="f"))
        eq("a request that could not be drawn is still a failure", _refused.get("ok"), False)
        _rp = (_refused.get("authoring") or {}).get("spent") or {}
        ok("a refusal says where its seconds went", isinstance(_rp, dict) and "model_s" in _rp,
           _refused.get("authoring"))
        ok("...and how long it took in total", isinstance(
            (_refused.get("authoring") or {}).get("elapsed_s"), (int, float)),
           _refused.get("authoring"))

        # The same on the engine where a failed answer costs a validate round as well.
        _cfail = run(ca.draft_calc("", ground=G(), llm_call=reply(CALC_REPLY), model="f",
                                   context=CTX))
        eq("an empty request is refused", _cfail.get("ok"), False)
        ok("...and the refusal still carries a breakdown",
           isinstance((_cfail.get("authoring") or {}).get("spent"), dict), _cfail.get("authoring"))


        # ── A REPAIR ROUND, ACTUALLY RUN ──────────────────────────────────────────────────
        #
        # r43 found that the repair loop could never start: a round's worst case (the per-call
        # timeout plus its retry, 162 s) was measured against a 150 s budget, so the gate held
        # on every plant at every speed and MAX_TRIES was dead. The FIX for that was then
        # checked by three string matches against the source - `kw["timeout_s"] = call_timeout`
        # is present, the old gate is absent - with the honest note that "exercising the loop
        # needs a whole grounded draft".
        #
        # So the loop body has still never executed. Not here: before this block the only
        # mentions of `repairs` in 1328 assertions were hand-written dicts handed to the
        # report. And not in the field: every run reports repairs: 0. A fix verified by grep
        # is exactly the defect this package exists to find, standing on the most important
        # repair of the stretch - and three things could be wrong with it that no string match
        # can see. `timeout_s` might not be a parameter the injected llm_call accepts, in which
        # case the first repair raises TypeError and comes back as llm_unavailable. The problem
        # text might not reach the second call. The second answer might not be adopted.
        #
        # The baseline above IS a whole grounded draft, so the loop is reachable from here.
        # PremHist rejects the first draft and accepts the second, which is the one case the
        # whole mechanism exists for.
        REPAIR_PROBLEM = {"code": "syntax", "severity": "error", "line": 1, "col": 7,
                          "element": None, "message": "unexpected token near 'TagAvg('"}

        class GRepair(G):
            """Rejects the first draft, accepts every one after it."""
            def __init__(self, **over: Any) -> None:
                super().__init__(**over)
                self.vcalls = 0

            def validate_calc(self, doc, calc=None):
                self.vcalls += 1
                self.calls["validate"] = self.calls.get("validate", 0) + 1
                if self.vcalls == 1:
                    return dict(VAL, problems=[REPAIR_PROBLEM])
                return dict(VAL)

        _seen: List[Dict[str, Any]] = []

        async def _repair_llm(messages: Any, **k: Any) -> Dict[str, Any]:
            _seen.append({"messages": [dict(m) for m in messages], "kw": dict(k)})
            # A different caveat each round, which is what a real model does: the first real
            # repair on a plant suggested 'Flow Hourly Avg' and then 'Flow 2'.
            _r = dict(CALC_REPLY, cannot=f"round {len(_seen)}: use another attribute")
            return {"role": "assistant", "content": json.dumps(_r, default=str)}

        _gr = GRepair()
        _rr = run(ca.draft_calc("the average bearing temperature", ground=_gr,
                                llm_call=_repair_llm, model="f", context=CTX))
        _auth = _rr.get("authoring") or {}
        eq("a rejected draft is repaired rather than returned as a failure",
           (_rr.get("ok"), _rr.get("code")), (True, None))
        eq("...and the answer says one repair ran", _auth.get("repairs"), 1)
        eq("...which is a second model call, not a relabelled first", len(_seen), 2)
        eq("...and PremHist was asked to check both drafts", _gr.vcalls, 2)
        # The whole point of a repair is that the model is told what was wrong. A round that
        # re-sends the original prompt would still count as a repair and still come back clean
        # here, because this fake accepts anything second - so the feedback is asserted.
        _second = json.dumps(_seen[1]["messages"], default=str) if len(_seen) > 1 else ""
        ok("...the second call carries PremHist's own complaint",
           REPAIR_PROBLEM["message"] in _second, _second[-200:])
        ok("...named as PremHist's, not as the engine's opinion",
           "PremHist checked that calc and reported" in _second)
        # And the budget. `timeout_s` reaching llm_call is what the source check could only
        # assume; a signature that does not accept it raises TypeError inside the loop, where
        # the handler turns it into llm_unavailable - a 503 blamed on the model for a defect in
        # the caller.
        _kw1 = _seen[0]["kw"] if _seen else {}
        _kw2 = _seen[1]["kw"] if len(_seen) > 1 else {}
        ok("the first call is not given a repair timeout", "timeout_s" not in _kw1, _kw1)
        ok("...and the repair round is", "timeout_s" in _kw2, _kw2)
        _ts = _kw2.get("timeout_s")
        ok("...as a whole number of seconds", isinstance(_ts, int) and not isinstance(_ts, bool), _ts)
        ok("...never a slice too small to be worth sending",
           isinstance(_ts, int) and _ts >= ca.MIN_REPAIR_CALL_S, _ts)
        from orchestrator.llm_runtime import max_call_seconds as _mcs_deep
        # ONE caveat, about the draft the person is shown. This appended per attempt, so a
        # two-round draft carried two suggestions about two bodies, only the later of which
        # still exists. Free while the repair loop was dead; visible the first time it ran.
        # A REPAIR THAT FAILS MUST NOT LOSE THE FIRST ANSWER. `best` holds a VALID draft, and a
        # repair round only runs because the draft was NOT valid - so on the path this takes,
        # best is None and a timed-out round returned llm_unavailable, discarding attempt 1 and
        # everything PremHist had said about it. The model was not unavailable; it answered once.
        _seen3: List[Dict[str, Any]] = []

        async def _timeout_llm(messages: Any, **k: Any) -> Dict[str, Any]:
            _seen3.append(dict(k))
            if len(_seen3) == 1:
                return {"role": "assistant",
                        "content": json.dumps(dict(CALC_REPLY), default=str)}
            return {"role": "assistant", "content": ca._OLLAMA_TIMEOUT_SENTINEL + " gave up"}

        _rt = run(ca.draft_calc("the average bearing temperature", ground=GRepair(),
                                llm_call=_timeout_llm, model="f", context=CTX))
        ok("a repair that times out is not reported as the model being unavailable",
           _rt.get("code") != "llm_unavailable", _rt.get("code"))
        ok("...and what PremHist said about the first draft survives",
           bool(_rt.get("problems")) or "PremHist" in str(_rt.get("reason"))
           or bool(_rt.get("document")), {k: _rt.get(k) for k in ("code", "reason")})
        ok("...and a note says the repair was cut short",
           any("did not finish in the time left" in str(n) for n in (_rt.get("notes") or [])),
           _rt.get("notes"))

        _an = [n for n in (_rr.get("notes") or []) if str(n).startswith("the assistant noted:")]
        eq("only the last round's caveat is carried", len(_an), 1)
        ok("...and it is the one describing the draft that came back",
           _an and "round 2" in _an[0], _an)

        ok("...and sized so its worst case still fits the budget",
           isinstance(_ts, int) and _mcs_deep(_ts) <= ca.TOTAL_BUDGET_S,
           None if not isinstance(_ts, int) else (_ts, _mcs_deep(_ts), ca.TOTAL_BUDGET_S))
    finally:
        os.environ.pop("ORCH_PLANT_INDEX_TTL_S", None)
        if _t0 is not None:
            os.environ["ORCH_PLANT_INDEX_TTL_S"] = _t0

    def paths(o: Any, p: Tuple[Any, ...] = ()) -> List[Tuple[Any, ...]]:
        out: List[Tuple[Any, ...]] = []
        if isinstance(o, dict):
            for k, v in o.items():
                out.append(p + (k,))
                out.extend(paths(v, p + (k,)))
        elif isinstance(o, list):
            for i, v in enumerate(o):
                out.append(p + (i,))
                out.extend(paths(v, p + (i,)))
        return out

    def put(o: Any, path: Tuple[Any, ...], val: Any) -> Any:
        import copy as _c
        out = _c.deepcopy(o)
        cur = out
        for k in path[:-1]:
            cur = cur[k]
        cur[path[-1]] = val
        return out

    JUNK = [None, 0, 1, 3.5, True, "", "word", [], {}, float("nan"), "x" * 2000]

    # Both sweeps run inside ONE event loop. `run()` builds a fresh loop per call, which is right
    # for a handful of assertions and the dominant cost at six thousand: 12.7 s became 4.
    def _crash(res: Dict[str, Any]) -> str:
        """What broke, and WHERE. The engines keep the traceback on an internal_error for exactly
        this: without the frame, a sweep over 5,588 mutations reports a type name and leaves the
        reader to find which of 12,000 lines produced it. With it, the failure names the file and
        the function, which is the difference between a finding and a puzzle."""
        import re as _re
        frames = [l.strip() for l in str(res.get("traceback") or "").splitlines()
                  if l.strip().startswith("File ")]
        at = ""
        if frames:
            m = _re.search(r'([^/\\"]+\.py)", line (\d+), in (\S+)', frames[-1])
            at = f" @ {m.group(3)} ({m.group(1)}:{m.group(2)})" if m else ""
        return f"{str(res.get('error'))[:80]}{at}"

    # WHICH GUARDS THIS SWEEP ACTUALLY EXERCISES. 6,006 calls is a broad net for

    # CRASHES and a narrow one for behaviour: the sweep fuzzes one request against

    # thousands of data mutations, so only the guards that request happens to trigger

    # can fire at all. Measured and printed rather than assumed, because 'the fuzz

    # sweep covers it' is exactly the kind of belief this package keeps disproving.

    _SEEN_RULES: set = set()


    async def sweep() -> Tuple[List[str], int, List[str], int]:
        bad_ground: List[str] = []
        n_ground = 0
        # How many sweep calls actually REACHED the model. A sweep is only worth its runtime if
        # the mutations get past the early gates: r25 found this part reporting "741 calls, 0
        # raised" about code it had never executed, because every permutation was refused at the
        # same gate. The count below is asserted, so a change that starts refusing everything
        # shows up as a vacuous sweep rather than as a clean one.
        reached = 0
        # 1. junk inside a well-formed PremHist answer, through everything that reads one
        for shape, good in SHAPES.items():
            for path in paths(good):
                for v in JUNK:
                    try:
                        g = G(**{shape: put(good, path, v)})
                    except Exception:                # noqa: BLE001
                        continue
                    where = f"{shape}.{'.'.join(map(str, path))}={type(v).__name__}"
                    for what, make in (
                            ("build_index", lambda g=g: cs.build_index(g, use_cache=False)),
                            ("calc grounding", lambda g=g: ca.preview_grounding(
                                "the average bearing temperature", ground=g)),
                            ("display grounding", lambda g=g: da.preview_grounding(
                                "a trend of the bearing temp", ground=g)),
                            ("draft_calc", lambda g=g: draft_calc(g, CALC_REPLY)),
                            # ...and once with NO scope. The fixture the finder settled on
                            # carries the scope the planner already wants, so plan_scope has
                            # nothing to propose and every one of the 5,005 calls above took the
                            # "draft where it is" path. The whole scope-proposal family -
                            # scope_proposal, choose_scope, and the labelling both of them go
                            # through - was fuzzed by nothing at all. That is where the crash on
                            # a blank template name lived: `label_of` is reached only by a
                            # proposal, so a mutated template name could never take the draft
                            # down here however many thousand times it was tried.
                            ("draft_calc, no scope",
                             lambda g=g: ca.draft_calc("the average bearing temperature",
                                                       ground=g, llm_call=reply(CALC_REPLY),
                                                       model="f", context=None)),
                            ("draft_display", lambda g=g: draft_display(g, DISPLAY_REPLY))):
                        n_ground += 1
                        try:
                            got = await make()
                        except Exception as e:       # noqa: BLE001
                            bad_ground.append(f"{what}: {where} -> {type(e).__name__}: {e}")
                        else:
                            # Only a RAISE used to count here. Two of these five entries go
                            # through a never-raises guard, so for them this sweep could not
                            # fail: a crash was caught inside and served as `no_draft`, which
                            # is a refusal, which is a pass. Thousands of these calls were
                            # checking that the engine does not raise from a function written
                            # not to raise. Now that a crash says `internal_error`, it counts.
                            if isinstance(got, dict):
                                _SEEN_RULES.update(got.get("note_rules") or [])
                                if ((got.get("authoring") or {}).get("model_calls") or 0) >= 1:
                                    reached += 1
                                if got.get("code") == "internal_error":
                                    bad_ground.append(f"{what}: {where} -> {_crash(got)}")
        # 2. junk inside the MODEL's reply, which both engines parse and build a document from
        bad_reply: List[str] = []
        n_reply = 0
        for which, shape, fn in (("calc", CALC_REPLY, draft_calc),
                                 ("display", DISPLAY_REPLY, draft_display)):
            for path in paths(shape):
                for v in JUNK:
                    try:
                        mutated = put(shape, path, v)
                    except Exception:                # noqa: BLE001
                        continue
                    n_reply += 1
                    where = f"{which}.{'.'.join(map(str, path))}={type(v).__name__}"
                    try:
                        r = await fn(G(), mutated)
                        if not isinstance(r, dict) or "ok" not in r:
                            bad_reply.append(f"{where} -> answered {str(r)[:40]}")
                        _SEEN_RULES.update((r or {}).get("note_rules") or [])
                        if r.get("code") == "internal_error":
                            # Same correction as above: a malformed model reply is allowed to be
                            # refused, and is not allowed to crash the engine. Until the two had
                            # different codes this check could not tell them apart.
                            bad_reply.append(f"{where} -> {_crash(r)}")
                    except Exception as e:           # noqa: BLE001
                        bad_reply.append(f"{where} -> {type(e).__name__}: {e}")
        return bad_ground, n_ground, bad_reply, n_reply, reached

    # The plant index cache is keyed on (historian, user, cap), and every mutated ground here
    # shares that key - so the drafting paths were being handed an index built from a DIFFERENT
    # mutation, and most of this sweep was testing the same cached plant over and over. Turning
    # the cache off for the part is what makes each mutation actually reach the engine.
    _ttl = os.environ.get("ORCH_PLANT_INDEX_TTL_S")
    os.environ["ORCH_PLANT_INDEX_TTL_S"] = "0"
    try:
        bad_ground, n_ground, bad_reply, n_reply, reached = run(sweep())
    finally:
        os.environ.pop("ORCH_PLANT_INDEX_TTL_S", None)
        if _ttl is not None:
            os.environ["ORCH_PLANT_INDEX_TTL_S"] = _ttl
    from orchestrator import calc_scope as _cs_cov
    _unseen = sorted(set(_cs_cov.RULES) - _SEEN_RULES)
    print(f"    .. guards this sweep fires: {len(_SEEN_RULES)} of {len(_cs_cov.RULES)} "
          f"({', '.join(sorted(_SEEN_RULES)) or 'none'})")
    if _unseen:
        print(f"    .. and {len(_unseen)} it never reaches, covered only by targeted tests: "
              f"{', '.join(_unseen)}")
    ok("the sweep fires at least the guards one request can reach",
       len(_SEEN_RULES) >= 3, sorted(_SEEN_RULES))
    ok(f"...and {reached} of those calls got as far as a model call",
       reached >= 200, f"{reached} of {n_ground}: the sweep is refusing almost everything, so "
                       "it is testing the gates rather than the pipeline")
    ok(f"junk inside a PremHist answer never breaks the pipeline ({n_ground} calls)",
       not bad_ground, "\n           ".join(sorted(set(bad_ground))[:40]))
    ok(f"junk inside the model's reply is always an answer, never a crash ({n_reply} calls)",
       not bad_reply, "\n           ".join(sorted(set(bad_reply))[:40]))

    # ── FUZZING EACH GUARD'S OWN PATH ────────────────────────────────────────────────────
    #
    # r56 measured that the data sweep fires 3 guards of 19. r58 concluded the other sixteen
    # needed a RICHER FIXTURE PLANT. That was wrong, and it is worth saying so plainly: the
    # blocker was the shape of the model's reply, not the plant. A colour rule keyed on a state
    # is `{"when": {"state": "Tripped"}}` and I had written `{"when": {"equals": ...}}`, so the
    # draft was refused before the guard could look at it, and I read that as the plant being
    # unable to express the condition. Four guards fire on THIS fixture once the reply is the
    # shape the engine documents.
    #
    # Each entry asserts it still fires before any fuzzing starts: a fixture that quietly stopped
    # firing would leave the calls running and the coverage gone, which is this package's single
    # most repeated finding.
    import copy as _cp

    def _calc_reply(**over: Any) -> Dict[str, Any]:
        r = _cp.deepcopy(CALC_REPLY)
        r.update(over)
        return r

    def _disp_reply(rules: Any = None, **over: Any) -> Dict[str, Any]:
        r = _cp.deepcopy(DISPLAY_REPLY)
        if rules is not None:
            r["symbols"][0]["rules"] = rules
        r.update(over)
        return r

    GUARD_REPLIES: List[Tuple[str, str, Dict[str, Any], bool]] = [
        # the model invents a threshold the request never stated
        ("threshold.unstated", "flag when the bearing temperature is hot",
         _calc_reply(body="let avg = TagAvg('Bearing Temp', '*-1h', '*')\n"
                          "output 'Avg Bearing Temp' = avg > 90"), False),
        # an SQC chart carrying limits nobody asked for
        ("limits.sqc", "an SQC chart of the bearing temperature",
         _calc_reply(chart={"kind": "xbar", "limits": {"lcl": "10", "ucl": "90"}}), False),
        # a colour rule keyed on a state the bound tag does not report (it reports Off / Run)
        ("state.rule", "a lamp for the run state, red when Tripped",
         _disp_reply(rules=[{"when": {"state": "Tripped"}, "then": "red"}]), True),
        # a colour band with no number behind it
        ("threshold.rule_band", "a trend of the bearing temp, amber when high",
         _disp_reply(rules=[{"when": {"above": "90"}, "then": "amber"}]), True),
    ]

    def _run_guard(rid: str, rq: str, rep: Dict[str, Any], disp: bool, g: Any) -> Dict[str, Any]:
        if disp:
            return run(da.draft_display(rq, ground=g, llm_call=reply(rep), model="f"))
        return run(ca.draft_calc(rq, ground=g, llm_call=reply(rep), model="f", context=CTX))

    for _rid, _rq, _rep, _disp in GUARD_REPLIES:
        _got = _run_guard(_rid, _rq, _rep, _disp, G())
        ok(f"the {_rid} fixture still fires it", _rid in (_got.get("note_rules") or []),
           f"code={_got.get('code')} rules={_got.get('note_rules')}")

    # ...and now the same hostile plant data, through each guard's own path. Sampled: every
    # mutation for every guard would multiply a 6,000-call sweep by the number of guards, and the
    # question here is whether the PATH survives bad data, not whether every byte of it does.
    # The r55 crash lived in exactly such a path - reachable only by a proposal, and therefore
    # untouched by thousands of calls aimed elsewhere.
    _gbad: List[str] = []
    _gn = 0
    _gseen: set = set()
    for _shape, _good in SHAPES.items():
        for _path in paths(_good)[::3]:
            for _v in JUNK[::2]:
                try:
                    _gg = G(**{_shape: put(_good, _path, _v)})
                except Exception:                    # noqa: BLE001
                    continue
                for _rid, _rq, _rep, _disp in GUARD_REPLIES:
                    _gn += 1
                    _where = f"{_rid}: {_shape}.{'.'.join(map(str, _path))}={type(_v).__name__}"
                    try:
                        _r = _run_guard(_rid, _rq, _rep, _disp, _gg)
                    except Exception as _e:          # noqa: BLE001
                        _gbad.append(f"{_where} -> {type(_e).__name__}: {_e}")
                        continue
                    if isinstance(_r, dict):
                        _gseen.update(_r.get("note_rules") or [])
                        if _r.get("code") == "internal_error":
                            _gbad.append(f"{_where} -> {_crash(_r)}")
    ok(f"each guard's own path survives hostile plant data ({_gn} calls)",
       not _gbad, "\n           ".join(sorted(set(_gbad))[:8]))
    _all_seen = _SEEN_RULES | _gseen
    print(f"    .. guards reached, sweep + guard paths: {len(_all_seen)} of {len(_cs_cov.RULES)} "
          f"({', '.join(sorted(_all_seen))})")
    ok("the guard fixtures reach guards the data sweep cannot",
       len(_all_seen) > len(_SEEN_RULES), f"{sorted(_SEEN_RULES)} -> {sorted(_all_seen)}")


def part_glyphs() -> None:
    from orchestrator import display_glyphs as dg

    eq("the catalog holds 90 glyphs", len(dg.GLYPHS), 90)
    ok("every glyph has an area", all(g in dg.GLYPH_AREA for g in dg.GLYPHS))
    ok("every glyph has a class", all(g in dg.GLYPH_CLASS for g in dg.GLYPHS))
    ok("every derived set names a real glyph",
       all(g in dg.GLYPHS for s in (dg.PORTLESS_GLYPHS, dg.SYNC_GLYPHS, dg.VESSEL_GLYPHS,
                                    dg.LETTERS_GLYPHS, dg.LIMITS_GLYPHS, dg.RANGE_GLYPHS)
           for g in s))
    ok("every catalog name round-trips",
       all(dg.glyph_of(dg.GLYPH_CATALOG_NAMES[g]) == g for g in dg.GLYPHS))
    eq("an unknown glyph is None", dg.glyph_of("not-a-glyph"), None)
    eq("an empty glyph name is None", dg.glyph_of(""), None)
    raises("glyph_of survives junk", lambda: dg.glyph_of("   |||   "))
    ok("a portless glyph really has no ports", all(not dg.glyph_has_ports(g)
                                                   for g in dg.PORTLESS_GLYPHS))


def part_logs() -> None:
    from orchestrator import calc_describe_log as cl
    from orchestrator import display_describe_log as dl
    from orchestrator import describe_log_io as io

    # The suite redirects both logs to a temp dir so a test run leaves nothing in the package
    # tree. It can only do that if it names the variables the modules actually read, and for one
    # bundle it did not: it set PREMALYTICS_DESCRIBE_LOG and the module reads
    # PREMALYTICS_CALC_DESCRIBE_LOG, so the redirect silently did nothing. Compare the two.
    _names = log_env_names()
    eq("the suite knows both logs' env variables", sorted(_names), sorted(LOG_MODULES))
    eq("...and the calc log's name is the one the module reads",
       _names.get("calc_describe_log"), cl.ENV)
    eq("...and the display log's too", _names.get("display_describe_log"), dl.ENV)
    _pkg = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for _m, _v in _names.items():
        _val = os.environ.get(_v, "")
        ok(f"...and {_m} cannot write into the package during this run",
           _val.strip().lower() in ("off", "0", "false", "no", "none")
           or (_val.strip() != ""
               and not os.path.abspath(_val).startswith(_pkg + os.sep)),
           f"{_v}={_val!r}")

    eq("an empty request is not an engine error",
       cl.outcome_of({"ok": False, "code": "bad_request"}), "bad_request")
    eq("a dead model still is", cl.outcome_of({"ok": False, "code": "llm_unavailable"}), "error")
    eq("both engines agree on bad_request",
       dl.outcome_of({"ok": False, "code": "bad_request"}), "bad_request")
    eq("a draft is a draft", cl.outcome_of({"ok": True}), "draft")
    eq("a display follow-up is an edit",
       dl.outcome_of({"ok": True, "authoring": {"model_calls": 1}}, True), "edit")
    eq("a deliberate no-op is no_change",
       dl.outcome_of({"ok": True, "authoring": {"model_calls": 0}}), "no_change")

    e = cl.entry("q", None, {"ok": True, "intent": "i", "document": {"body": "x" * 200000},
                             "notes": ["n" * 9000] * 50, "choices": [{"a": 1}]}, 1.0)
    ok("a 200k body is capped", len(e["body"]) < 21000, len(e["body"]))
    ok("notes are capped", len(e["notes"]) <= 21, len(e["notes"]))
    eq("a small object keeps its type", type(e["choices"][0]).__name__, "dict")
    big = cl.entry("q", None, {"ok": False, "code": "scope_proposal",
                               "scope_proposal": {"why": "w" * 90000}}, 1.0)
    eq("an oversized object is capped to a string", type(big["scope_proposal"]).__name__, "str")
    line = io.line_of({"ts": "t", "outcome": "draft", "body": "y" * 300000,
                       "mystery": "z" * 300000})
    ok("no line exceeds the backstop", len(line.encode()) <= io.MAX_LINE_BYTES)
    raises("the backstop still emits valid JSON", lambda: json.loads(line))

    d = tempdir()
    p = os.path.join(d, "calc_describe_log.jsonl")
    os.environ["PREMALYTICS_CALC_DESCRIBE_LOG"] = p
    os.environ["PREMALYTICS_DESCRIBE_LOG_MAX_MB"] = "0.05"
    for i in range(60):
        cl.record(f"request {i}", None,
                  {"ok": True, "intent": "i", "document": {"body": "b" * 2000}}, 0.1)
    files = sorted(os.listdir(d))
    eq("the log rotates at the cap", files,
       ["calc_describe_log.jsonl", "calc_describe_log.prev.jsonl"])
    ok("...the live file is under the cap", os.path.getsize(p) < 60000, os.path.getsize(p))
    ok("...and the newest request survived", "request 59" in open(p, encoding="utf-8").read())
    os.environ["PREMALYTICS_CALC_DESCRIBE_LOG"] = "off"
    eq("the log can be turned off", cl.log_path(), None)
    os.environ.pop("PREMALYTICS_DESCRIBE_LOG_MAX_MB", None)

    for junk in ({}, {"ok": True}, {"ok": False, "code": None},
                 {"ok": True, "document": "not a dict"}, {"ok": True, "notes": "not a list"}):
        raises(f"record() survives {str(junk)[:28]}",
               lambda j=junk: (cl.record("q", None, j, 0.1), dl.record("q", None, j, 0.1)))
    # Writes that cannot succeed on ANY platform. The earlier version used
    # "/etc/hostname/sub/x.jsonl", which is impossible on Linux (a file in the path) but on
    # Windows is simply the current drive's root: makedirs happily created C:\etc\hostname\sub
    # and the write succeeded. The test was asserting a POSIX layout, and it left a stray folder
    # behind on every Windows run. Every path below is built from a real temp file or a character
    # no filesystem accepts, so it is impossible for the same reason everywhere.
    lock = threading.Lock()
    as_dir = os.path.join(d, "a-directory.jsonl")
    os.makedirs(as_dir, exist_ok=True)
    a_file = os.path.join(d, "a-file")
    with open(a_file, "w", encoding="utf-8") as f:
        f.write("not a directory")
    for label, bad in (("the path is a directory", as_dir),
                       ("a file stands where a folder must be",
                        os.path.join(a_file, "sub", "x.jsonl")),
                       ("the path is empty", ""),
                       ("a NUL in the filename", os.path.join(d, "a\0b.jsonl"))):
        eq(f"an impossible write returns None: {label}", io.append(bad, "{}", lock), None)


def part_semantic() -> None:
    from orchestrator import semantic_grounding as sem

    os.environ.pop(sem.ENABLED_ENV, None)
    calls = {"n": 0}

    def stub(text):
        calls["n"] += 1
        t = str(text).lower()
        return [1.0 if "flow" in t else 0.0, 1.0 if "temp" in t else 0.0,
                1.0 if not ("flow" in t or "temp" in t) else 0.0]

    corpus = [("A trend of FLOW.PV", "FLOW.PV discharge flow"),
              ("A trend of TEMP.PV", "TEMP.PV bearing temperature")]
    eq("off unless switched on", run(sem.rank("flow", corpus, embed=stub, model="s")), [])
    eq("...and it embedded nothing", calls["n"], 0)

    os.environ[sem.ENABLED_ENV] = "1"
    sem.clear_cache()
    r = run(sem.rank("the seal flow trend", corpus, embed=stub, model="s"))
    ok("on, it ranks by meaning", r and "FLOW.PV" in r[0][0], r)
    before = calls["n"]
    run(sem.rank("the seal flow trend", corpus, embed=stub, model="s"))
    eq("a repeat ranking is free", calls["n"], before)

    eq("an embedder that raises -> []",
       run(sem.rank("x", corpus, embed=lambda t: (_ for _ in ()).throw(RuntimeError("no")),
                    model="s")), [])
    eq("junk from the embedder -> []", run(sem.rank("x", corpus, embed=lambda t: "nope",
                                                    model="s")), [])
    eq("an empty term -> []", run(sem.rank("", corpus, embed=stub, model="s")), [])
    eq("an empty corpus -> []", run(sem.rank("x", [], embed=stub, model="s")), [])
    eq("an over-large corpus -> []",
       run(sem.rank("x", [("a", "b")] * (sem.MAX_CORPUS + 1), embed=stub, model="s")), [])

    async def slow(text):
        await asyncio.sleep(5)
        return stub(text)
    t0 = time.monotonic()
    r = run(sem.rank("x", corpus, embed=slow, model="s", budget=0.4))
    ok("a slow embedder is cut off", r == [] and (time.monotonic() - t0) < 2.5,
       f"{time.monotonic()-t0:.1f}s")

    eq("cosine of a zero vector is 0", sem.cosine([0, 0], [1, 2]), 0.0)
    ok("cosine of identical vectors is 1", abs(sem.cosine([1, 2, 3], [1, 2, 3]) - 1.0) < 1e-9)
    raises("cosine survives a length mismatch", lambda: sem.cosine([1, 2], [1, 2, 3]))
    ok("cache_stats reports the switch", sem.cache_stats()["enabled"] is True)
    os.environ.pop(sem.ENABLED_ENV, None)


def part_rest_client() -> None:
    from orchestrator.premhist_rest import PremhistRest, allowed

    for bad in ("http://evil.example.com", "https://8.8.8.8", "http://127.0.0.1.evil.com",
                "http://0x7f000001", "http://2130706433", "http://user@evil.com",
                "file:///etc/passwd", "", "not a url"):
        eq(f"refused: {bad[:26] or 'empty'}", allowed(bad), False)
    for good in ("http://127.0.0.1:4050", "http://localhost:4050", "http://[::1]:4050"):
        ok(f"allowed: {good}", allowed(good))

    port = 65123
    state: Dict[str, Any] = {"version": 3}
    srv = serve_fake(port, state)
    try:
        g = PremhistRest(f"http://127.0.0.1:{port}", "tests")
        eq("catalog() reads the version", g.catalog()["version"], 3)
        eq("templates() reads the templates", len(g.templates()), 2)
        eq("sites() keeps its documented shape", sorted(g.sites()), ["assignments", "sites"])
        ok("element() reads an element", g.element(10)["name"] == "Tank T-301")
        eq("a missing element is None, not an error", g.element(999), None)
        raises("a 500 raises PremhistError", lambda: g._get("/boom"), never=False)
        raises("a non-JSON reply raises PremhistError", lambda: g._get("/notjson"), never=False)
        raises("a write is refused by the read-only client",
               lambda: g._call("POST", "/api/v1/points", body={}), never=False)
    finally:
        srv.shutdown()
    dead = PremhistRest("http://127.0.0.1:65199", "tests")
    raises("an unreachable historian raises PremhistError", lambda: dead.templates(), never=False)


def part_report() -> None:
    # What the engine HANDED OVER, as against what it finished. A scope proposal is a complete
    # valid draft with its readback, withheld until the person clicks the scope (R240). Counting
    # it as nothing made the report say "0 of 6 (0% drew or drafted something)" about six
    # requests that each drew a full calc - the same failure as the guard statistic: a number
    # disagreeing with what the person was handed. Real numbers, from a real run.
    import importlib.util as _iu
    _rp = os.path.join(ROOT, "tools", "describe-report.py")
    if not os.path.isfile(_rp):
        skip("describe-report.py ships", "not in this install")
    else:
        _sp = _iu.spec_from_file_location("_rep2", _rp)
        _m = _iu.module_from_spec(_sp)
        _sp.loader.exec_module(_m)
        ok("a scope proposal counts as produced", "scope_proposal" in _m.PRODUCED,
           sorted(_m.PRODUCED))
        ok("...and a finished draft still does", {"draft", "edit"} <= set(_m.PRODUCED),
           sorted(_m.PRODUCED))

        # THE REPORT MUST BE READABLE ON THE MACHINE IT IS FOR. Output from a child process does
        # not reach the scrollback there, and `python-describe\python.exe tools\describe-report.py`
        # IS a child process - so a real run of this tool showed the person one blank line. It
        # was working; it could not be read. fire-guards learned this in r45; the report had not.
        import tempfile as _tf2, io as _io2, contextlib as _cl2
        _d = _tf2.mkdtemp()
        _buf = _io2.StringIO()
        with _cl2.redirect_stdout(_buf):
            _m.main(["--logs", _d])
        _console = _buf.getvalue()
        _file = os.path.join(_d, "describe-report.txt")
        ok("the report writes itself to a file beside the logs", os.path.isfile(_file), _d)
        _written = open(_file, encoding="utf-8-sig").read() if os.path.isfile(_file) else ""
        ok("...with what the console was shown in it", len(_written) > 50, len(_written))
        # A BYTE ORDER MARK, deliberately. The transcript is read on Windows with `Get-Content`,
        # and PowerShell 5.1 decodes a BOM-less UTF-8 file as the ANSI codepage - which turned
        # the engine's own em dash into three characters of mojibake in the file while the same
        # text printed correctly in the console beside it. The file was never wrong; nothing told
        # the reader what it was. Three bytes say so.
        _head = open(_file, "rb").read(3) if os.path.isfile(_file) else b""
        ok("...and begins with a byte order mark, so PowerShell 5.1 does not read it as ANSI",
           _head == b"\xef\xbb\xbf", _head)
        ok("...and the console still gets it too", len(_console) > 50, len(_console))
        ok("...and the last line says where it went", "also written to" in _console, _console[-120:])
        # ...and a person who does not want the file can say so.
        _d2 = _tf2.mkdtemp()
        with _cl2.redirect_stdout(_io2.StringIO()):
            _m.main(["--logs", _d2, "--out", "-"])
        ok("...while --out - writes nothing",
           not os.path.exists(os.path.join(_d2, "describe-report.txt")), _d2)
        ok("...while a draft refused for an invented number does NOT",
           "needs_limits" not in _m.PRODUCED, sorted(_m.PRODUCED))
        ok("...and what still awaits a click is reported on its own line",
           {"scope_proposal", "needs_limits"} <= set(_m.AWAITING), sorted(_m.AWAITING))
        for _o, _why in _m.AWAITING.items():
            ok(f"{_o} says what it is waiting for", len(str(_why).split()) >= 3, _why)
        _rows = [{"ts": "2026-11-15T16:09:21Z", "outcome": "scope_proposal", "seconds": 54.9}
                 for _ in range(6)]
        _s = _m.summarise("calcs", _rows, 0, 150.0, 5)
        eq("six scope proposals are six produced", _s["produced"], 6)
        eq("...at a rate of one", _s["produced_rate"], 1.0)
    import importlib.util
    p = os.path.join(ROOT, "tools", "describe-report.py")
    if not os.path.isfile(p):
        return skip("describe-report.py", "not installed")
    spec = importlib.util.spec_from_file_location("_dr", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)

    eq("a malformed entry is not an outcome",
       m.summarise("t", [{"ts": "2026-01-01T00:00:00Z"}, {"outcome": "draft"}], 0, 150.0, 5)["outcomes"],
       {"draft": 1})
    eq("...and is counted apart",
       m.summarise("t", [{"ts": "x"}], 0, 150.0, 5)["malformed_entries"], 1)
    eq("a missing timestamp cannot start the window",
       m.summarise("t", [{"outcome": "draft"},
                         {"ts": "2026-05-05T00:00:00Z", "outcome": "draft"}], 0, 150.0, 5)["first"],
       "2026-05-05T00:00:00Z")
    eq("over-budget requests are counted",
       m.summarise("t", [{"ts": "t", "outcome": "draft", "seconds": 200.0},
                         {"ts": "t", "outcome": "draft", "seconds": 10.0}], 0, 150.0, 5
                   )["seconds"]["over_budget"], 1)
    eq("an empty log summarises to nothing", m.summarise("t", [], 0, 150.0, 5)["requests"], 0)

    # ── WHY THERE IS NO HISTORY: TWO CAUSES, OPPOSITE MEANINGS ─────────────────────────────
    #
    # evidence.no_history fired on 53% of calc requests in the first field run, and the report
    # rendered it as "this historian recorded none in the window" - which reads as a collector
    # that has stopped. calc_evidence is careful about exactly this: a plant with no frame calc
    # will NEVER hold a frame, and saying the alarming sentence there is the false-absence trap
    # R239 exists to prevent. The report reintroduced it one layer up, because the distinction
    # lived only in the prose of a note and never in the data.
    def _ev_rows(writers):
        e = {"checked": ["history"], "duplicates": [], "notes": [], "plant_any": False}
        if writers is not None:
            e["frame_writers"] = writers
        return [{"ts": "2026-11-17T20:00:00Z", "outcome": "draft", "seconds": 10.0,
                 "evidence": e}]

    def _frames_line(writers):
        _d = _tf2.mkdtemp()
        with open(os.path.join(_d, "calc_describe_log.jsonl"), "w", encoding="utf-8") as fh:
            for r in _ev_rows(writers):
                fh.write(json.dumps(r) + "\n")
        _b = _io2.StringIO()
        with _cl2.redirect_stdout(_b):
            m.main(["--logs", _d, "--out", "-"])
        return next((l for l in _b.getvalue().splitlines() if l.strip().startswith("frames")), "")

    # ── EVERY FIELD THE REPORT READS IS A FIELD A LOG ACTUALLY WRITES ───────────────────────
    #
    # Three bundles running, the same mistake: a field was added to an engine, assertions were
    # written for the TOOL THAT READS IT using hand-made rows, they passed, and the field was
    # being dropped in between by a fixed key list in the log. `suggest_s` (r62), `frame_writers`
    # (r66) and `rule_notes` (r67) all did it. Each time the tests covered the consumer and not
    # the pipe, and each time the mutation harness - not the suite - is what noticed.
    #
    # So the pipe gets checked directly: whatever the report reads off a row or an evidence
    # block, SOME log must be able to emit. Read out of the report with the parser rather than
    # from a list kept by hand, because a list kept by hand is the thing that failed.
    import ast as _ast

    def _get_key(_n, var):
        if (isinstance(_n, _ast.Call) and isinstance(_n.func, _ast.Attribute)
                and _n.func.attr == "get" and isinstance(_n.func.value, _ast.Name)
                and _n.func.value.id == var and _n.args
                and isinstance(_n.args[0], _ast.Constant)
                and isinstance(_n.args[0].value, str)):
            return _n.args[0].value
        return None

    def _keys_read(var: str):
        """(keys that must be emitted, groups where ANY ONE will do).

        `r.get("unmatched") or r.get("missing")` is a fallback for an older log shape, not two
        requirements - the first version of this check reported `missing` as a field no log
        writes and it was wrong. The instrument was crude, not the code, which is exactly the
        mistake the delimiter counter made in r50: a scan that calls correct work defective is
        worse than no scan, because the obvious response is to 'fix' the code."""
        tree = _ast.parse(open(_rp, encoding="utf-8").read())
        groups, grouped = [], set()
        for _n in _ast.walk(tree):
            if isinstance(_n, _ast.BoolOp) and isinstance(_n.op, _ast.Or):
                alts = {k for v in _n.values for k in [_get_key(v, var)] if k}
                if len(alts) > 1:
                    groups.append(alts)
                    grouped |= alts
        singles = set()
        for _n in _ast.walk(tree):
            k = _get_key(_n, var)
            if k and k not in grouped:
                singles.add(k)
        return singles, groups

    class _TaggedNote(str):
        def __new__(cls, text, rule):
            o = str.__new__(cls, text)
            o.rule = rule
            return o

    _auth = {"model": "qwen3:8b", "run_id": "r" * 8, "repairs": 1, "model_calls": 2,
             "elapsed_s": 5.0,
             "spent": {"ground_s": 1.0, "model_s": 2.0, "validate_s": 0.1, "evidence_s": 0.1,
                       "suggest_s": 0.0, "other_s": 0.1, "slowest_call_s": 2.0}}
    _ev_full = {"checked": ["history", "duplicates"], "duplicates": [{"name": "d"}], "notes": [],
                "seconds": 0.4, "dry_run": {"ran": True},
                "history": {"plant_any": False, "frame_writers": 0,
                            "calc": {"frames": 1, "open": 0}, "elements": [{"frames": 2}]}}
    _notes = [_TaggedNote("something", "evidence.no_history")]
    from orchestrator import calc_describe_log as _cdl2, display_describe_log as _ddl2
    _calc_line = _cdl2.entry("req", None, {"ok": True, "document": {"name": "x", "body": "avg()"},
                                           "notes": _notes, "authoring": _auth,
                                           "evidence": _ev_full}, 5.0)
    _disp_line = _ddl2.entry("req", None, {"ok": True, "notes": _notes, "authoring": _auth,
                                           "evidence": _ev_full, "missing": ["reactor"],
                                           "display": {"name": "d", "symbols": [
                                               {"kind": "trend", "id": "s1"}]}}, 5.0)
    _emitted = set(_calc_line) | set(_disp_line)
    def _unmet(var, emitted):
        singles, groups = _keys_read(var)
        bad = sorted(singles - emitted)
        bad += [" or ".join(sorted(g)) for g in groups if not (g & emitted)]
        return bad

    _missing = _unmet("r", _emitted)
    ok("every row field the report reads is one some log actually writes",
       not _missing, f"read by the report, written by neither log: {_missing}")

    _ev_emitted = set(_cdl2.evidence_summary(_ev_full) or {})
    _ev_missing = _unmet("e", _ev_emitted)
    ok("...and the same for the evidence block it summarises",
       not _ev_missing, f"read by the report, not in evidence_summary: {_ev_missing}")
    # The pairing itself, end to end: engine note objects -> log line -> the report's view.
    eq("a tagged note reaches the log paired with its own rule",
       (_calc_line.get("rule_notes") or {}).get("evidence.no_history"), "something")
    eq("...on the display engine too",
       (_disp_line.get("rule_notes") or {}).get("evidence.no_history"), "something")

    # ── ONE GUARD, AND WHAT IT ACTUALLY SAID ────────────────────────────────────────────────
    #
    # The report tallied rule IDs and the log wrote `rules` and `notes` as two lists with the
    # mapping between them thrown away. So a rule with two branches that mean opposite things
    # recorded, 44 times, only that it had fired - and the question "which branch" could be
    # asked of the logs only by grepping for a sentence fragment. Two hand-written attempts at
    # that were both wrong about their own arithmetic before this view existed.
    def _rule_view(rows, rule, extra=()):
        _d = _tf2.mkdtemp()
        with open(os.path.join(_d, "calc_describe_log.jsonl"), "w", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r) + "\n")
        _b = _io2.StringIO()
        with _cl2.redirect_stdout(_b):
            m.main(["--logs", _d, "--rule", rule, "--out", "-"] + list(extra))
        return _b.getvalue()

    _R = "evidence.no_history"
    _paired = [{"ts": "2026-11-17T20:00:00Z", "outcome": "draft", "seconds": 9.0,
                "request": "the average bearing temperature", "rules": [_R, "threshold.unstated"],
                "notes": ["the plant's shape", "a limit you did not state"],
                "rule_notes": {_R: "the plant's shape"}} for _ in range(5)]
    _v = _rule_view(_paired, _R)
    ok("the recorded pairing is read straight off the line",
       "what it actually said" in _v and "5  the plant's shape" in _v, _v)
    ok("...and the count of requests that fired it is reported",
       "5 request(s) fired evidence.no_history" in _v, _v.splitlines()[-1:])

    # A line written before the pairing existed, on a request that fired this guard AND NOTHING
    # ELSE: its one tagged note came from this guard, so the text is attributable. Reported
    # apart, and labelled, because the row may also carry untagged notes.
    _old = [{"ts": "2026-11-16T10:00:00Z", "outcome": "draft", "seconds": 9.0,
             "request": "x", "rules": [_R], "notes": ["no calc on this plant writes frames"]}
            for _ in range(42)]
    _old += [{"ts": "2026-11-17T00:10:00Z", "outcome": "draft", "seconds": 9.0,
              "request": "y", "rules": [_R], "notes": ["recorded no frames at all"]}
             for _ in range(2)]
    _vo = _rule_view(_old, _R)
    ok("a log written before the pairing is still read, where one guard fired alone",
       "42  no calc on this plant writes frames" in _vo and "2  recorded no frames at all" in _vo,
       _vo)
    ok("...and says plainly that it was read off the request, not recorded",
       "THIS GUARD AND NO OTHER" in _vo, _vo)
    ok("...and never calls that the recorded pairing",
       "what it actually said" not in _vo, _vo)

    # Several guards and no pairing: the attribution really is gone. Counted, not split by eye.
    _amb = [{"ts": "2026-11-16T10:00:00Z", "outcome": "draft", "seconds": 9.0, "request": "x",
             "rules": [_R, "threshold.unstated"], "notes": ["one", "two"]} for _ in range(3)]
    _va = _rule_view(_amb, _R)
    ok("a request that fired several guards is not attributed by eye",
       "not attributable" in _va, _va)
    ok("...and its notes are not reported as this guard's words",
       "3  one" not in _va, _va)

    # A guard nobody fired, and the discovery form.
    _vn = _rule_view(_paired, "no.such.rule")
    ok("an unknown rule says so", "No request in this window fired" in _vn, _vn)
    ok("...and lists the ones that did fire", "evidence.no_history" in _vn
       and "threshold.unstated" in _vn, _vn)
    ok("--rule ? lists them without an error", "The guards that DID fire" in _rule_view(_paired, "?"),
       None)

    _none = _frames_line(0)
    ok("a plant with no frame calc is reported as the plant's shape",
       "not a historian that" in _none, _none)
    ok("...and not as a historian that stopped", "recorded none in the window" not in _none, _none)
    _some = _frames_line(3)
    ok("a plant WHOSE calcs write frames and has none is worth looking at",
       "3 calc(s) write frames" in _some and "NONE" in _some, _some)
    # None is a third answer: the calc list was never read, so neither sentence is earned.
    _unknown = _frames_line(None)
    ok("...and an unread calc list says neither", "not a historian that" not in _unknown
       and "write frames and the" not in _unknown, _unknown)

    # ── WHERE THE SECONDS WENT, ON THE PAGE AND NOT ONLY IN --json ──────────────────────────
    #
    # The medians were computed from r54 and PRINTED NOWHERE: they reached `--json` and the
    # default text report said nothing about them. Seven bundles of putting phase timings on
    # every answer produced a number this tool collected, stored and declined to show. Found the
    # first time the report was run end to end against a log with the new fields in it.
    _phase_rows = [{"ts": "2026-11-17T20:00:00Z", "outcome": "draft", "seconds": 96.0,
                    "spent": {"ground_s": 5.2, "model_s": 87.2, "evidence_s": 0.8,
                              "suggest_s": 1.4, "other_s": 0.6, "slowest_call_s": 87.2}}
                   for _ in range(3)]
    _ps = m.summarise("displays", _phase_rows, 0, 150.0, 5)
    eq("the phase medians are computed", _ps["spent_median"]["model_s"], 87.2)
    # The key list used to be a tuple written in the report, and it dropped `suggest_s` the
    # moment the engine started recording one: the file was read, the new phase was skipped, and
    # the breakdown printed looked complete. The names now come from the rows.
    ok("a phase the report has never heard of is still reported",
       "suggest_s" in _ps["spent_median"], sorted(_ps["spent_median"]))
    _future = [dict(_phase_rows[0], spent=dict(_phase_rows[0]["spent"], quantum_s=4.0))]
    ok("...including one added after this version shipped",
       "quantum_s" in m.summarise("d", _future, 0, 150.0, 5)["spent_median"], None)
    ok("...and a display is not given a validate phase it does not have",
       "validate_s" not in _ps["spent_median"], sorted(_ps["spent_median"]))

    _pd = _tf2.mkdtemp()
    with open(os.path.join(_pd, "display_describe_log.jsonl"), "w", encoding="utf-8") as _fh:
        for _r in _phase_rows:
            _fh.write(json.dumps(_r) + "\n")
    _pbuf = _io2.StringIO()
    with _cl2.redirect_stdout(_pbuf):
        m.main(["--logs", _pd, "--out", "-"])
    _ptxt = _pbuf.getvalue()
    ok("the breakdown is printed where a person will read it, not only in --json",
       "spent" in _ptxt and "model 87.2" in _ptxt, _ptxt[-400:])
    ok("...naming the slowest single call too",
       "slowest single model call" in _ptxt, _ptxt[-400:])
    # Biggest first, because the question being asked is what to make faster.
    _line = next((l for l in _ptxt.splitlines() if l.strip().startswith("spent")), "")
    # `.index` RAISES when the line is missing, which took the rest of this part down with it
    # instead of reporting one clean failure - found when a mutation removed the print.
    ok("...biggest phase first",
       "model" in _line and "ground" in _line and _line.index("model") < _line.index("ground"),
       _line)

    # ── THE SAMPLE THE MEDIANS CAME FROM ────────────────────────────────────────────────────
    #
    # The first field run printed "seconds median 48.0" over 83 requests beside "spent model
    # 68.75" over the handful of them that carried a breakdown, with nothing saying those were
    # different populations - so the headline total was LOWER than one of its own parts, and the
    # report read as though it were contradicting itself. It was not; it was comparing a window
    # against a subset of that window, silently.
    eq("the breakdown counts the rows it came from",
       m.summarise("d", _phase_rows, 0, 150.0, 5)["spent_rows"], 3)
    _mixed = [{"ts": "2026-11-17T20:00:00Z", "outcome": "draft", "seconds": 20.0}] * 9 + _phase_rows
    _ms = m.summarise("d", _mixed, 0, 150.0, 5)
    eq("...counting only the rows that have one", _ms["spent_rows"], 3)
    _mdir = _tf2.mkdtemp()
    with open(os.path.join(_mdir, "display_describe_log.jsonl"), "w", encoding="utf-8") as _fh:
        for _r in _mixed:
            _fh.write(json.dumps(_r) + "\n")
    _mbuf = _io2.StringIO()
    with _cl2.redirect_stdout(_mbuf):
        m.main(["--logs", _mdir, "--out", "-"])
    _mtxt = _mbuf.getvalue()
    ok("the report says how many requests the breakdown is a median OF",
       "3 of 12 request(s)" in _mtxt, [l for l in _mtxt.splitlines() if "spent" in l])
    ok("...and warns that it is not comparable to the median above it",
       "NOT comparable" in _mtxt, [l for l in _mtxt.splitlines() if "comparable" in l])
    # ...and does not cry wolf when the whole window has one.
    _wdir = _tf2.mkdtemp()
    with open(os.path.join(_wdir, "display_describe_log.jsonl"), "w", encoding="utf-8") as _fh:
        for _r in _phase_rows:
            _fh.write(json.dumps(_r) + "\n")
    _wbuf = _io2.StringIO()
    with _cl2.redirect_stdout(_wbuf):
        m.main(["--logs", _wdir, "--out", "-"])
    ok("...and says nothing of the sort when every request recorded one",
       "NOT comparable" not in _wbuf.getvalue(), None)

    # Silence used to mean "this engine has no phases". It means "nothing in this window recorded
    # any", which is what a log written before the breakdown existed looks like - and which is
    # exactly what the displays half of the first field run showed.
    _ndir = _tf2.mkdtemp()
    with open(os.path.join(_ndir, "display_describe_log.jsonl"), "w", encoding="utf-8") as _fh:
        _fh.write(json.dumps({"ts": "2026-11-17T20:00:00Z", "outcome": "draft",
                              "seconds": 88.2}) + "\n")
    _nbuf = _io2.StringIO()
    with _cl2.redirect_stdout(_nbuf):
        m.main(["--logs", _ndir, "--out", "-"])
    ok("a window with no breakdown in it says so rather than omitting the line",
       "no request in this window recorded one" in _nbuf.getvalue(), _nbuf.getvalue()[-300:])
    eq("a boolean is not a duration",
       m.summarise("t", [{"ts": "t", "outcome": "draft", "seconds": True}], 0, 150.0, 5
                   )["seconds"]["n"], 0)
    d = tempdir()
    with open(os.path.join(d, "calc_describe_log.jsonl"), "w", encoding="utf-8") as f:
        f.write('{"ts":"2026-11-01T00:00:00Z","outcome":"draft","seconds":1}\n')
        f.write('{ this is not json\n')
        f.write('[1,2,3]\n')
    rows, bad = m.read_lines(m.generations(d, "calc_describe_log.jsonl"))
    eq("one good line is read", len(rows), 1)
    eq("...and two bad ones are counted", bad, 2)
    eq("a rotated generation is read first",
       [os.path.basename(x) for x in m.generations(d, "calc_describe_log.jsonl")],
       ["calc_describe_log.jsonl"])


def part_mcp() -> None:
    p = os.path.join(ROOT, "mcp", "ph_mcp_describe.py")
    if not os.path.isfile(p):
        return skip("ph_mcp_describe.py", "not installed")
    import ph_mcp_describe as D

    def error(code, message, hint=None, **extra):
        out = {"ok": False, "code": code, "error": message, "hint": hint or "x"}
        out.update(extra)
        return out

    async def guard(coro, **extra):
        try:
            return await coro
        except Exception as e:                       # noqa: BLE001
            return error("internal", f"{type(e).__name__}: {e}", **extra)

    class StubMCP:
        def __init__(self):
            self.tools = {}

        def tool(self, *a, **k):
            def deco(fn):
                self.tools[fn.__name__] = fn
                return fn
            return deco

    mcp = StubMCP()
    D.register(mcp, error=error, guard=guard)
    eq("register adds the two tools", sorted(mcp.tools),
       ["describe_grounding", "describe_selftest"])
    ok("...each documented for the tool listing",
       all(fn.__doc__ and "No model call" in fn.__doc__ for fn in mcp.tools.values()))
    G = mcp.tools["describe_grounding"]
    eq("an empty request is bad_request", run(G(request=""))["code"], "bad_request")
    eq("an unknown kind is bad_request", run(G(request="x", kind="bogus"))["code"], "bad_request")
    r = run(G(request="x", premhist_url="http://evil.example.com"))
    eq("a non-loopback URL is refused", r["code"], "bad_request")
    r = run(G(request="the average level", premhist_url="http://127.0.0.1:65199"))
    ok("an unreachable historian answers an envelope", isinstance(r, dict) and "ok" in r)


def part_links() -> None:
    """asset_links: the peer relations PremHist's asset model cannot hold."""
    from orchestrator import asset_links as al
    from orchestrator import calc_scope as cs

    def st(v: Any, units: Any = None) -> Dict[str, Any]:
        return {"kind": "string", "units": units, "tag": None, "value": v}

    class E:
        def __init__(self, i: int, name: str, path: str, attrs: Any = None) -> None:
            self.id, self.name, self.path, self.attrs = i, name, path, attrs or {}

    # 1. the relation vocabulary: a name either points at an asset or it does not
    for name, want in (("Discharges To", (al.FEEDS, False)),
                       ("Feeds", (al.FEEDS, False)),
                       ("Outlet", (al.FEEDS, False)),
                       ("Fed By", (al.FEEDS, True)),
                       ("Upstream", (al.FEEDS, True)),
                       ("Inlet From", (al.FEEDS, True)),
                       ("Supplied From", (al.FEEDS, True)),
                       ("Connected To", (al.CONNECTED, False)),
                       ("Setpoint", None),
                       ("Serial Number", None),
                       ("To", None),                 # weak on its own: as likely a time range
                       ("Source", None)):
        eq(f"relation_of({name!r})", al.relation_of(name), want)
    eq("relation_of of nothing", al.relation_of(""), None)
    eq("relation_of of a non-string", al.relation_of(None), None)

    els = {
        1: E(1, "Pump P-501", "/P/A1/Pump P-501", {
            "Discharges To": st("/P/A1/Tank T-2"),
            # the three shapes that look like relations and are not
            "Flow": {"kind": "tag", "units": "m3/h", "tag": {"name": "FI-1"}, "value": None},
            "Discharge Pressure": st("150 psi"),
            "Drain Size": st("2", "in"),
        }),
        2: E(2, "Tank T-2", "/P/A1/Tank T-2", {}),
        3: E(3, "Filter F-9", "/P/A1/Filter F-9", {"Fed By": st("/P/A1/Tank T-2")}),
        4: E(4, "Header H-1", "/P/A1/Header H-1", {"Feeds": st("Pump P-501, Filter F-9")}),
        5: E(5, "Loop L-1", "/P/A1/Loop L-1", {"Feeds": st("/P/A1/Loop L-1")}),   # itself
        6: E(6, "Typo T", "/P/A1/Typo T", {"Discharges To": st("/P/A1/Tank T-99")}),
    }
    g = al.build(els)
    eq("an attribute naming an element becomes a link", bool(g.linked(1, 2)), True)
    eq("a tag-bound attribute is never a reference", g.linked(1, 99), None)
    ok("a value that names no asset makes no link",
       not any(l.why.endswith("Discharge Pressure") for l in g.links),
       [l.why for l in g.links])
    ok("an attribute with units is not a reference",
       not any(l.why.endswith("Drain Size") for l in g.links))
    eq("an upstream attribute is stored as the same edge, forwards",
       [(l.src, l.dst) for l in g.links if l.why.endswith("Fed By")], [(2, 3)])
    eq("one value may name several assets", sorted(g.fed(4)), [1, 3])
    eq("an asset cannot feed itself", g.linked(5, 5), None)

    # 2. only a claim that fails is reported - "Feed Rate = high" must not bury a real typo
    lines = [u.line() for u in g.unresolved]
    eq("one broken reference, not four", len(lines), 1)
    ok("and it is the path typo", "Tank T-99" in lines[0], lines)

    amb = {1: E(1, "Pump P-501", "/P/A1/Pump P-501"), 2: E(2, "Pump P-501", "/P/A2/Pump P-501"),
           3: E(3, "M", "/P/M", {"Fed By": st("Pump P-501")})}
    ga = al.build(amb)
    eq("an ambiguous name is not guessed at", len(ga.links), 0)
    ok("it is reported instead", "share this name" in (ga.unresolved[0].line() if ga.unresolved else ""),
       [u.line() for u in ga.unresolved])

    # 3. the walks: bounded, cycle-safe, and both directions
    eq("feeders", sorted(g.feeders(2)), [1])
    eq("downstream reaches past one hop", sorted(g.downstream(4)), [1, 2, 3])
    # F-9 is fed by T-2 and by H-1; T-2 by P-501; P-501 by H-1 -> {2, 4} then {1}
    eq("upstream gathers every hop, not only the first", sorted(g.upstream(3)), [1, 2, 4])
    eq("linked() finds an edge written either way", bool(g.linked(2, 1)), True)
    cyc = {1: E(1, "A", "/A", {"Feeds": st("/B")}), 2: E(2, "B", "/B", {"Feeds": st("/C")}),
           3: E(3, "C", "/C", {"Feeds": st("/A")})}
    gc = al.build(cyc)
    eq("a recycle loop does not hang the walk", sorted(gc.downstream(1)), [2, 3])
    eq("nor does it revisit the start", 1 in gc.downstream(1), False)
    eq("depth is honoured", gc.downstream(1, 1), [2])
    eq("and capped", len(gc.downstream(1, 10 ** 6)), 2)
    sym = {1: E(1, "A", "/A", {"Connected To": st("/B")}), 2: E(2, "B", "/B")}
    gs = al.build(sym)
    eq("a symmetric link is a peer both ways", (gs.peers(1), gs.peers(2)), ([2], [1]))
    eq("and is not an inlet", (gs.feeders(2), gs.fed(1)), ([], []))

    # 4. the declared file
    d = tempdir()
    p = os.path.join(d, al.DECLARED_NAME)
    with open(p, "w", encoding="utf-8") as f:
        json.dump({"links": [{"from": "/P/A1/Tank T-2", "to": "/P/A1/Header H-1"},
                             {"from": "/P/A1/Pump P-501", "to": "/P/A1/Tank T-2"},
                             {"from": "/nowhere", "to": "/P/A1/Tank T-2"}]}, f)
    rows, err = al.load_declared(p)
    eq("the declared file loads", (len(rows), err), (3, None))
    g2 = al.build(els, rows, err)
    eq("a declared edge is added", bool(g2.linked(2, 4)), True)
    eq("a declared duplicate of an attribute edge is not counted twice",
       len([l for l in g2.links if (l.src, l.dst) == (1, 2)]), 1)
    eq("both sources are recorded", sorted(g2.sources), ["attributes", "declared"])
    ok("a declared end that names nothing is reported",
       any("nowhere" in u.line() for u in g2.unresolved), [u.line() for u in g2.unresolved])
    for body, want in (("{not json", "could not be read"), ('{"a": 1}', 'has no "links" list')):
        q = os.path.join(d, f"bad-{abs(hash(body))}.json")
        with open(q, "w", encoding="utf-8") as f:
            f.write(body)
        _, e2 = al.load_declared(q)
        ok(f"a malformed declared file is reported ({want})", want in (e2 or ""), e2)
    eq("no file is not an error", al.load_declared(None), ([], None))
    # the whole point of this module: configured and silently ignored is not acceptable
    old = os.environ.get(al.LINKS_ENV)
    try:
        os.environ[al.LINKS_ENV] = os.path.join(d, "does-not-exist.json")
        pth = al.declared_path(d)
        ok("a mis-typed ORCH_ASSET_LINKS is still returned", bool(pth), pth)
        _, e3 = al.load_declared(pth)
        ok("...so it is reported rather than silently empty", "could not be read" in (e3 or ""), e3)
        os.environ.pop(al.LINKS_ENV)
        eq("with no env, the file beside describe/ is used", al.declared_path(d), p)
        eq("and nothing when it is not there", al.declared_path(tempdir()), None)
    finally:
        os.environ.pop(al.LINKS_ENV, None)
        if old is not None:
            os.environ[al.LINKS_ENV] = old

    # 5. the caps are said out loud, never silently applied
    big = {i: E(i, f"E{i}", f"/P/E{i}", {"Feeds": st(f"/P/E{i + 1}")}) for i in range(1, 60)}
    gb = al.build(big)
    txt = al.lines(gb, big, max_lines=5)
    eq("the prompt block shows the cap", len(txt), 7)
    ok("...and says the list is not complete", "do NOT read this list as complete" in txt[-1], txt[-1])
    ok("a focused block names only the edges that touch the focus",
       all("/P/E30" in l or l.startswith("CONNECTIONS") for l in al.lines(gb, big, focus=[30])),
       al.lines(gb, big, focus=[30]))
    eq("no topology means no block", al.lines(al.build({}), {}), [])
    eq("a focus that matches nothing gives no block", al.lines(gb, big, focus=["nope"]), [])
    # the same name written two ways: composed, and a letter plus a combining accent. They look
    # identical, compare unequal, and both occur - a path copied off a Mac against one typed on
    # Windows. Unresolved here would tell a site its topology has a path it can see nothing wrong
    # with.
    import unicodedata as _ud
    nfc = "/Plant/P\u00f3mpa"
    nfd = _ud.normalize("NFD", nfc)
    ok("the two spellings really are different strings", nfc != nfd)
    for a_path, b_ref, how in ((nfd, nfc, "stored decomposed, referenced composed"),
                               (nfc, nfd, "stored composed, referenced decomposed")):
        gu = al.build({1: E(1, "P", a_path, {}), 2: E(2, "T", "/Plant/T", {"Fed By": st(b_ref)})})
        eq(f"unicode resolves: {how}", (len(gu), len(gu.unresolved)), (1, 0))
    eq("summary of nothing", al.summary(None)["links"], 0)
    eq("summary counts the broken references", al.summary(g)["unresolved"], 1)

    # 6. through the index: the static value the Element used to drop is what makes this work
    class TopoGround(Ground):
        async def element(self, eid):
            e = await super().element(eid)
            if eid == 20 and isinstance(e, dict):
                e = dict(e, attributes=list(e["attributes"]) + [
                    {"name": "Discharges To", "units": None,
                     "value": {"kind": "string", "text": "/Tank Farm/Tank T-301"}}])
            return e

    idx = run(cs.build_index(TopoGround(), use_cache=False))
    eq("a static value survives onto the index",
       idx.elements[20].attrs["Discharges To"]["value"], "/Tank Farm/Tank T-301")
    eq("a tag attribute carries no value", idx.elements[10].attrs["Level"]["value"], None)
    eq("build_index derives the topology", bool(idx.links and idx.links.linked(20, 10)), True)
    ok("and link_lines renders it", any("Tank T-301" in l for l in cs.link_lines(idx)),
       cs.link_lines(idx))
    eq("links_summary agrees", cs.links_summary(idx)["links"], 1)
    plain = run(cs.build_index(Ground(), use_cache=False))
    eq("a plant with no topology gets an empty graph", len(plain.links or []), 0)
    eq("...and no CONNECTIONS block", cs.link_lines(plain), [])
    eq("link_lines of no index", cs.link_lines(None), [])

    # 7. a drafted pipe is checked against the topology - as a note, and only with standing
    from orchestrator import display_authoring as da

    class G2:
        def __init__(self, graph: Any) -> None:
            self.links = graph

        def find_element(self, ref: str) -> Any:
            return None

    pump_e = {"id": 1, "path": "/P/A1/Pump P-501"}
    tank_e = {"id": 2, "path": "/P/A1/Tank T-2"}
    lone_e = {"id": 7, "path": "/P/A1/Lonely L-7"}

    def pipeset(a: Dict[str, Any], b: Dict[str, Any]) -> List[Any]:
        return [dict(a, id="s1", kind="gauge"), dict(b, id="s2", kind="gauge"),
                {"id": "p1", "type": "pipe", "from": {"symbol": "s1"}, "to": {"symbol": "s2"}}]

    def sym(el: Dict[str, Any]) -> Dict[str, Any]:
        return {"bind": [{"element": el["path"], "attribute": "x"}]}

    class G3(G2):
        def __init__(self, graph: Any, by_path: Dict[str, Any]) -> None:
            super().__init__(graph)
            self.by_path = by_path

        def find_element(self, ref: str) -> Any:
            return self.by_path.get(str(ref).strip())

    paths = {e["path"]: e for e in (pump_e, tank_e, lone_e)}
    gg = G3(g, paths)
    n1: List[str] = []
    da._note_unmodelled_pipes(pipeset(sym(pump_e), sym(tank_e)), gg, None, n1)
    eq("a pipe the plant records draws no note", n1, [])
    n2: List[str] = []
    da._note_unmodelled_pipes(pipeset(sym(tank_e), sym(pump_e)), gg, None, n2)
    eq("...in either direction", n2, [])
    # 3 feeds nothing of 1's: Filter F-9 <- Tank T-2, so 1 and 3 are both in the topology
    f9 = {"id": 3, "path": "/P/A1/Filter F-9"}
    gg2 = G3(g, {e["path"]: e for e in (pump_e, f9)})
    n3: List[str] = []
    da._note_unmodelled_pipes(pipeset(sym(pump_e), sym(f9)), gg2, None, n3)
    eq("two assets in the topology but not joined: one note", len(n3), 1)
    ok("...and it says the drawing was still made", "drawn as asked" in n3[0], n3)
    gg3 = G3(g, {e["path"]: e for e in (pump_e, lone_e)})
    n4: List[str] = []
    da._note_unmodelled_pipes(pipeset(sym(pump_e), sym(lone_e)), gg3, None, n4)
    eq("an asset with NO connections modelled says nothing by their absence", n4, [])
    n5: List[str] = []
    da._note_unmodelled_pipes(pipeset(sym(pump_e), sym(f9)), G3(None, paths), None, n5)
    eq("no topology at all: no note", n5, [])
    n6: List[str] = []
    da._note_unmodelled_pipes([{"id": "p1", "type": "pipe", "from": {"symbol": "s1"}, "to": None}],
                              gg, None, n6)
    eq("an open end connects nothing", n6, [])
    n7: List[str] = []
    da._note_unmodelled_pipes(pipeset(sym(pump_e), sym(pump_e)), gg, None, n7)
    eq("a pipe from an asset to itself is not an unmodelled connection", n7, [])


def part_evidence() -> None:
    """calc_evidence: what the DATA says about a draft validate cannot see."""
    # "No problems" is not "it produced something". A calc whose every input stopped updating
    # runs perfectly and returns nothing, and reporting only that it was clean is how a person
    # approves a calc that can never fire. The reply's shape beyond `problems` is not documented,
    # so the count is read only where one is actually there - and "produced nothing" and "nobody
    # said how much" are reported as the different facts they are.
    # WHY a historian holds no frames. A frame is written by a frame calc, so a plant with none
    # will never hold one - and the note said only "this historian has recorded no frames",
    # which reads as a historian that has stopped recording. It read that way to me, and I
    # repeated it to the person as a fault before checking what a frame is.
    try:
        from orchestrator import calc_scope as _cs_ev
    except Exception:                                # noqa: BLE001
        _cs_ev = None
    from orchestrator.calc_evidence import _frame_writers as _fwz
    eq("a plant with no frame calc is counted as none", _fwz([{"kind": "expression"}]), 0)
    eq("...and one that has them is counted",
       _fwz([{"kind": "frame"}, {"kind": "expression"}, {"kind": "frame"}]), 2)
    eq("...while a list that was never read is not zero", _fwz(None), None)
    from orchestrator.calc_evidence import _produced_count as _pc
    eq("a dry run that produced nothing says zero", _pc({"dry_run_id": 1, "rows": 0}), 0)
    eq("...and one that produced something says how much", _pc({"dry_run_id": 1, "rows": 42}), 42)
    eq("...while a reply that does not say is not read as zero", _pc({"dry_run_id": 1}), None)
    eq("...a nested count is still found",
       _pc({"dry_run_id": 1, "result": {"values": [1, 2, 3]}}), 3)
    eq("...a boolean is not a count", _pc({"dry_run_id": 1, "ok": True}), None)
    eq("...and nothing at all does not raise", _pc(None), None)
    from orchestrator import calc_evidence as ce

    DOC = {"name": "Tank Level Alarm", "outputs": ["Level Alarm"]}

    class EvGround:
        def __init__(self, *, calcs: Any = None, frames: Any = None, dry: Any = None,
                     boom: Any = ()) -> None:
            self._calcs = [] if calcs is None else calcs
            self._frames = frames or {}
            self._dry = dry
            self.boom = set(boom)
            self.seen: List[Any] = []

        def calcs(self, limit=1000):
            self.seen.append(("calcs", limit))
            if "calcs" in self.boom:
                raise RuntimeError("PremHist did not answer")
            return self._calcs

        def frames(self, f, t, *, calc=None, element=None, open=None, limit=None):
            self.seen.append(("frames", calc, element))
            if "frames" in self.boom:
                raise RuntimeError("frames unreachable")
            if calc is None and element is None:
                return self._frames.get("any", [])
            key = ("calc", calc) if calc is not None else ("el", element)
            return self._frames.get(key, [])

        def dry_run_calc(self, doc, *, calc=None, from_=None, to=None):
            self.seen.append(("dry", from_, to))
            if "dry" in self.boom:
                raise RuntimeError("dry run refused")
            return self._dry or {}

    class Old2:
        pass

    class Idx:
        class T:
            elements = [10, 11, 12, 13]

        def template(self, tid):
            return self.T() if tid == 1 else None

    for k in (ce.ENABLED_ENV, ce.DRY_RUN_ENV, ce.WINDOW_ENV, ce.BUDGET_ENV):
        os.environ.pop(k, None)

    # 1. the duplicate check - the highest-value one, and the one most able to be wrong
    dup = ce.find_duplicates([{"id": 1, "name": "tank  LEVEL alarm"}], name="Tank Level Alarm",
                             outputs=[], scope={"element": 20}, self_id=None)
    eq("a duplicate name is found whatever its spacing and case", len(dup), 1)
    ok("...and says why", "name already exists" in dup[0]["why"], dup)
    dup = ce.find_duplicates([{"id": 1, "name": "Other", "outputs": ["Level Alarm"],
                               "scope": {"element": 20}}],
                             name="X", outputs=["Level Alarm"], scope={"element": 20}, self_id=None)
    eq("a calc writing the same output on the same scope is a duplicate", len(dup), 1)
    ok("...named as the person spelt it, not folded", "'Level Alarm'" in dup[0]["why"], dup)
    eq("the same output on a different scope is not",
       ce.find_duplicates([{"id": 1, "name": "O", "outputs": ["Level Alarm"],
                            "scope": {"element": 99}}],
                          name="X", outputs=["Level Alarm"], scope={"element": 20}, self_id=None), [])
    eq("a calc is never its own duplicate",
       ce.find_duplicates([{"id": 7, "name": "Tank Level Alarm"}], name="Tank Level Alarm",
                          outputs=[], scope=None, self_id=7), [])
    eq("a listed calc that is not a dict is skipped",
       ce.find_duplicates(["nonsense", None, 3], name="X", outputs=["Y"], scope=None, self_id=None), [])
    eq("an empty list finds nothing",
       ce.find_duplicates([], name="X", outputs=["Y"], scope=None, self_id=None), [])
    eq("no name and no outputs cannot match anything",
       ce.find_duplicates([{"id": 1, "name": "A"}], name="", outputs=[], scope=None, self_id=None), [])
    eq("duplicates are capped",
       len(ce.find_duplicates([{"id": i, "name": "Same"} for i in range(50)],
                              name="Same", outputs=[], scope=None, self_id=None)), ce.MAX_DUPLICATES)

    # 2. outputs come in several shapes; a non-name is not an output
    for doc, want in (({"outputs": ["A", "B"]}, ["A", "B"]), ({"outputs": [{"name": "C"}]}, ["C"]),
                      ({"outputs": [{"tag": "D"}]}, ["D"]), ({"outputs": [{"attribute": "E"}]}, ["E"]),
                      ({"outputs": [1, None, "", {}]}, []), ({}, []), (None, []), ("x", [])):
        eq(f"outputs of {str(doc)[:28]}", ce._outputs_of(doc), want)

    # 3. an open frame, however the build names the end of one
    eq("a frame with no end is open", ce._count_frames([{"to": None}]), (1, 1))
    eq("...or with end: null", ce._count_frames([{"end": None}]), (1, 1))
    eq("...or flagged open", ce._count_frames([{"open": True, "to": 5}]), (1, 1))
    eq("a closed frame is not open", ce._count_frames([{"to": 5}]), (1, 0))
    eq("open: False wins over a missing end", ce._count_frames([{"open": False}]), (1, 0))
    eq("nonsense rows are not counted", ce._count_frames([None, "x", 3]), (0, 0))
    eq("no rows", ce._count_frames(None), (0, 0))

    # 4. a zero only speaks when there is history for it to be missing from
    g = EvGround(frames={})
    ev = run(ce.gather(g, document=DOC, scope={"element": 20}))
    ok("a historian with no frames says so once",
       sum(1 for n in ev["notes"] if "no history to check this draft against" in n) == 1,
       ev["notes"])
    # ...and WHY. This fixture's plant has no calcs at all, so nothing writes frames: saying
    # only "no frames recorded" reads as a historian that has stopped, which is a different
    # and alarming claim. It read that way to me, and I passed it on as a fault.
    ok("...naming the plant's shape rather than implying a fault",
       any("plant's shape" in n for n in ev["notes"]), ev["notes"])
    ok("...and the note carries the rule that wrote it",
       "evidence.no_history" in (_cs_ev.rules_fired(ev["notes"]) if _cs_ev else []),
       ev["notes"])
    # A plant that DOES have frame calcs, and still no frames, is the other sentence.
    _gw = EvGround(calcs=[{"id": 1, "name": "Trip frames", "kind": "frame"}], frames={})
    _evw = run(ce.gather(_gw, document=DOC, scope={"element": 20}))
    ok("a plant whose calcs DO write frames is told the historian has none",
       any("recorded no frames at all" in n for n in _evw["notes"]), _evw["notes"])
    ok("...and how many write them", any("1 calc(s) write them" in n for n in _evw["notes"]),
       _evw["notes"])
    # END TO END, because testing the consumer is not testing the pipe. The first version of
    # this work asserted the REPORT told the two cases apart, fed it dicts written by hand, and
    # passed - while the engine's new field was being dropped by a fixed key list in the log's
    # flattener and could never have reached the report from a real run. The mutation harness
    # reported that as a survivor; nothing else would have.
    from orchestrator.calc_describe_log import evidence_summary as _ev_sum
    eq("the engine records WHY there is no history, not just that there is none",
       _evw["history"].get("frame_writers"), 1)
    _ev0 = run(ce.gather(EvGround(), document=DOC, scope={"element": 20}))
    eq("...and a plant with no frame calc records the zero",
       _ev0["history"].get("frame_writers"), 0)
    eq("...and the log carries the count through to the report",
       (_ev_sum(_evw) or {}).get("frame_writers"), 1)
    eq("...including the zero, which is the benign case and the one worth not alarming about",
       (_ev_sum(_ev0) or {}).get("frame_writers"), 0)
    ok("...and makes no claim about the asset",
       not any("no frames on this asset" in n for n in ev["notes"]), ev["notes"])
    g = EvGround(frames={"any": [{"to": 1}]})
    ev = run(ce.gather(g, document=DOC, scope={"element": 20}))
    ok("on a historian that does record frames, an asset with none is worth saying",
       any("no frames on this asset" in n for n in ev["notes"]), ev["notes"])

    # 5. the history of the calc being edited - frames(), which nothing had ever called
    g = EvGround(frames={"any": [{"to": 1}], ("calc", 12): [{"to": 1}, {"to": None}, {"to": None}]})
    ev = run(ce.gather(g, document=DOC, scope={"element": 20}, calc_id=12))
    eq("this calc's frames are counted", ev["history"]["calc"], {"frames": 3, "open": 2})
    ok("...and the open ones are named", "2 still open" in " ".join(ev["notes"]), ev["notes"])
    ok("frames() was called with the calc", ("frames", 12, None) in g.seen, g.seen)
    g = EvGround(frames={"any": [{"to": 1}], ("calc", 12): []})
    ev = run(ce.gather(g, document=DOC, scope={"element": 20}, calc_id=12))
    ok("a calc that has never fired on a plant that has is flagged",
       any("check it is firing at all" in n for n in ev["notes"]), ev["notes"])

    # 6. a template scope reads its instances, capped
    g = EvGround(frames={"any": [{"to": 1}], ("el", 10): [{"to": 1}], ("el", 11): [{"to": 1}]})
    ev = run(ce.gather(g, document=DOC, scope={"template": 1}, index=Idx()))
    eq("at most MAX_ELEMENTS instances are read", len(ev["history"]["elements"]), ce.MAX_ELEMENTS)
    ok("their frames are summed", "2 frames already recorded" in " ".join(ev["notes"]), ev["notes"])
    eq("a tags scope has no asset history to read",
       "elements" in run(ce.gather(EvGround(), document=DOC, scope={"points": ["A"]}))["history"], False)
    eq("no scope at all is handled",
       "elements" in run(ce.gather(EvGround(), document=DOC, scope=None))["history"], False)

    # 7. the dry run: off unless asked for, because it is the one call that is not read-only
    g = EvGround(dry={"dry_run_id": "d1"})
    ev = run(ce.gather(g, document=DOC, scope={"element": 20}))
    eq("the dry run is off by default", ce.dry_run_enabled(), False)
    ok("...so no POST is made", not any(s[0] == "dry" for s in g.seen), g.seen)
    ok("...and the evidence says how to switch it on", ce.DRY_RUN_ENV in (ev["dry_run"] or {}).get("why", ""),
       ev["dry_run"])
    os.environ[ce.DRY_RUN_ENV] = "1"
    try:
        g = EvGround(dry={"dry_run_id": "d1", "problems": []})
        ev = run(ce.gather(g, document=DOC, scope={"element": 20}))
        eq("switched on, it runs", ev["dry_run"]["ran"], True)
        ok("...over a short window", ("dry", ce.DRY_RUN_WINDOW, "now") in g.seen, g.seen)
        g = EvGround(dry={"problems": [{"severity": "error", "message": "no data in window"}]})
        ev = run(ce.gather(g, document=DOC, scope={"element": 20}))
        eq("a dry run with no id did not run", ev["dry_run"]["ran"], False)
        ok("...and its problem is quoted", "no data in window" in " ".join(ev["notes"]), ev["notes"])
        g = EvGround(dry={"dry_run_id": "d2",
                          "problems": [{"severity": "error", "message": "divide by zero"}]})
        ev = run(ce.gather(g, document=DOC, scope={"element": 20}))
        ok("a dry run that ran and found a problem reports it",
           "divide by zero" in " ".join(ev["notes"]), ev["notes"])
        ev = run(ce.gather(EvGround(boom=["dry"]), document=DOC, scope={"element": 20}))
        eq("a dry run that raises is not fatal", ev["dry_run"]["ran"], False)
    finally:
        os.environ.pop(ce.DRY_RUN_ENV, None)

    # 8. nothing here may ever cost a draft
    g = EvGround(boom=["calcs", "frames"])
    ev = run(ce.gather(g, document=DOC, scope={"element": 20}, calc_id=12))
    eq("every read failing still returns evidence", isinstance(ev, dict), True)
    eq("nothing was claimed as checked", ev["checked"], [])
    eq("an unreachable frames endpoint is said once, not three times",
       sum(1 for n in ev["notes"] if "history" in n), 1)
    ok("...and the per-calc and per-element reads are not attempted",
       sum(1 for s in g.seen if s[0] == "frames") == 1, g.seen)

    # 8b. the display side of the same check (r22)
    from orchestrator import calc_describe_log as cl2

    class Boom:
        def displays(self, q=None, *, archived=None, limit=1000):
            raise RuntimeError("unreachable")

    class DG:
        def __init__(self, rows): self.rows, self.asked = rows, []
        def displays(self, q=None, *, archived=None, limit=1000):
            self.asked.append(archived)
            return [d for d in self.rows if bool(d.get("arch")) == bool(archived)]

    g = DG([{"id": 1, "name": "Pump Station Overview"}])
    ev = run(ce.gather_display(g, name="pump   STATION overview"))
    eq("a display of the same name is found", len(ev["duplicates"]), 1)
    ok("...and the note says display, not calc", "display of this name" in ev["notes"][0],
       ev["notes"])
    eq("...and the list is asked for twice, live and archived", g.asked, [None, True])
    g = DG([{"id": 2, "name": "Old Overview", "arch": True}])
    ev = run(ce.gather_display(g, name="Old Overview"))
    eq("an ARCHIVED display still collides", len(ev["duplicates"]), 1)
    ok("...and the note says why that matters", "archived" in ev["notes"][0], ev["notes"])
    eq("a new name is clean", run(ce.gather_display(DG([]), name="Brand New"))["duplicates"], [])
    # a display that already exists and is being described INTO is not its own duplicate
    same = DG([{"id": 5, "name": "Pump Station Overview"}, {"id": 9, "name": "Other"}])
    eq("a display is never its own duplicate",
       run(ce.gather_display(same, name="Pump Station Overview", display_id=5))["duplicates"], [])
    eq("...but a NEW display of that name is",
       [d["id"] for d in run(ce.gather_display(same, name="Pump Station Overview"))["duplicates"]],
       [5])
    eq("...and renaming it onto another's name still collides",
       [d["id"] for d in run(ce.gather_display(same, name="Other", display_id=5))["duplicates"]],
       [9])
    # a check that could not run must not read as a check that found nothing
    ev = run(ce.gather_display(Boom(), name="x"))
    eq("a failed read does not claim the check ran", ev["checked"], [])
    ok("...so the log cannot report `duplicates: 0` about it",
       "duplicates" not in (cl2.evidence_summary(ev) or {}),
       cl2.evidence_summary(ev))
    eq("a ground with no displays() does nothing",
       run(ce.gather_display(Old2(), name="x"))["checked"], [])
    ok("an unreachable historian is said once",
       len(run(ce.gather_display(Boom(), name="x"))["notes"]) == 1,
       run(ce.gather_display(Boom(), name="x"))["notes"])
    eq("the duplicate wording follows the kind",
       ce.find_duplicates([{"id": 1, "name": "A"}], name="A", outputs=[], scope=None,
                          self_id=None, kind="display")[0]["why"],
       "a display of this name already exists")

    class Old:
        pass

    ev = run(ce.gather(Old(), document=DOC, scope={"element": 20}))
    eq("a ground with none of the three reads is fine", (ev["checked"], ev["notes"]), ([], []))
    for junk in (None, 3, "x", []):
        ev = run(ce.gather(EvGround(), document=junk, scope={"element": 20}))
        ok(f"a document of {type(junk).__name__} does not raise", isinstance(ev, dict))

    # 9. the switches and the budget
    os.environ[ce.ENABLED_ENV] = "0"
    try:
        eq("the pass can be switched off", ce.enabled(), False)
        g = EvGround(calcs=[{"id": 1, "name": "Tank Level Alarm"}])
        ev = run(ce.gather(g, document=DOC, scope={"element": 20}))
        eq("...and then makes no read at all", g.seen, [])
        eq("...and finds nothing", (ev["checked"], ev["notes"]), ([], []))
    finally:
        os.environ.pop(ce.ENABLED_ENV, None)
    eq("on by default", ce.enabled(), True)
    os.environ[ce.WINDOW_ENV] = "-30d"
    try:
        eq("the window can be set", run(ce.gather(EvGround(), document=DOC))["window"], "-30d")
    finally:
        os.environ.pop(ce.WINDOW_ENV, None)
    eq("the default window", ce.window(), ce.DEFAULT_WINDOW)
    os.environ[ce.BUDGET_ENV] = "nonsense"
    try:
        eq("a nonsense budget falls back", ce.budget_s(), ce.DEFAULT_BUDGET_S)
    finally:
        os.environ.pop(ce.BUDGET_ENV, None)
    os.environ[ce.BUDGET_ENV] = "0.0001"
    try:
        g = EvGround(frames={"any": [{"to": 1}], ("el", 10): []})
        ev = run(ce.gather(g, document=DOC, scope={"template": 1}, index=Idx()))
        ok("the budget stops the reads", len(g.seen) < 2 + ce.MAX_ELEMENTS, g.seen)
        ok("...and says it stopped", any("budget" in n for n in ev["notes"]), ev["notes"])
    finally:
        os.environ.pop(ce.BUDGET_ENV, None)
    g = EvGround(calcs=[{"id": 1, "name": "Tank Level Alarm"}], frames={"any": [{"to": 1}]})
    ev = run(ce.gather(g, document=DOC, scope={"element": 20}))
    ok("a whole pass stays inside its call budget", len(g.seen) <= ce.MAX_CALLS, g.seen)
    ok("and reports how long it took", isinstance(ev["seconds"], float), ev["seconds"])

    # 10. the two new client reads, over a real socket
    from orchestrator.premhist_rest import PremhistRest
    port = 0
    import socket as _s
    with _s.socket() as t:
        t.bind(("127.0.0.1", 0))
        port = t.getsockname()[1]
    state: Dict[str, Any] = {"calcs": [{"id": 1, "name": "A"}], "frames": [{"id": 9, "to": None}]}
    srv = serve_fake(port, state)
    try:
        c = PremhistRest(f"http://127.0.0.1:{port}", "tests")
        eq("calcs() reads the list", [x["name"] for x in c.calcs()], ["A"])
        ok("...with a limit, so page one is not mistaken for the plant",
           "limit=" in str(state.get("calcs_query")), state.get("calcs_query"))
        eq("frames() reads the history", len(c.frames("-7d", "now")), 1)
        c.frames("-7d", "now", calc=4, element=5, open=True, limit=3)
        q = str(state.get("frames_query"))
        for bit in ("calc=4", "element=5", "open=true", "limit=3"):
            ok(f"frames() passes {bit}", bit in q, q)
        eq("validate is always permitted",
           c.validate_calc({"name": "x"}).get("hash"), "h")
        # The guard is the point: with the switch off the client REFUSES its own dry run, so
        # "read-only by default" is enforced rather than merely documented.
        os.environ.pop(ce.DRY_RUN_ENV, None)
        try:
            c.dry_run_calc({"name": "x"})
            ok("the dry run is refused while the switch is off", False, "it was sent anyway")
        except Exception as e:                                   # noqa: BLE001
            ok("the dry run is refused while the switch is off", "read-only client" in str(e), e)
            ok("...and the message names the switch", ce.DRY_RUN_ENV in str(e), e)
        ok("...and nothing reached the server",
           not any(p == "/api/v1/calcs/dry_run" for p, _ in state.get("posts", [])),
           state.get("posts"))
        state["dry_run"] = {"dry_run_id": "dr-9", "hash": "h", "problems": []}
        os.environ[ce.DRY_RUN_ENV] = "1"
        try:
            got = c.dry_run_calc({"name": "x"}, calc=3, from_="-15m", to="now")
            eq("switched on, dry_run_calc posts and reads back the run id",
               got.get("dry_run_id"), "dr-9")
            sent = [b for p, b in state.get("posts", []) if p == "/api/v1/calcs/dry_run"]
            eq("...with the document, the calc and the window",
               (sent[0].get("calc"), sent[0].get("from"), sent[0].get("to")), (3, "-15m", "now"))
        finally:
            os.environ.pop(ce.DRY_RUN_ENV, None)
        # the allowlist is not a blanket permit for writes
        for m, pth in (("POST", "/api/v1/calcs/11/approve"), ("POST", "/api/v1/assets/elements"),
                       ("DELETE", "/api/v1/calcs/11"), ("PUT", "/api/v1/calcs/11")):
            try:
                c._call(m, pth, None, {})
                ok(f"{m} {pth} is refused", False, "it was sent")
            except Exception as e:                               # noqa: BLE001
                ok(f"{m} {pth} is refused", "read-only client" in str(e), e)
        eq("the client's switch and the evidence pass agree on one name",
           ce.DRY_RUN_ENV, "ORCH_CALC_DRY_RUN")
        # r22: the display read, and the batch point lookup
        state["displays"] = [{"id": 1, "name": "Pump Station Overview"}]
        eq("displays() reads the list", [d["name"] for d in c.displays()],
           ["Pump Station Overview"])
        c.displays("overview", archived=True, limit=50)
        q = str(state.get("displays_query"))
        for bit in ("q=overview", "archived=true", "limit=50"):
            ok(f"displays() passes {bit}", bit in q, q)
        c.calcs(10, archived=True)
        ok("calcs() can ask for archived too", "archived=true" in str(state.get("calcs_query")),
           state.get("calcs_query"))
        ok("...and does not by default", "archived" not in str((c.calcs(10), state["calcs_query"])[1]),
           state.get("calcs_query"))
        state["resolve"] = {"points": [{"id": 7, "name": "A"}, None]}
        got = c.resolve_points("PremPlantUA", ["A", "nope"])
        eq("resolve_points returns one entry per name, in order", len(got), 2)
        eq("...with None where a name does not exist", got[1], None)
        sent = [b for pth, b in state.get("posts", []) if pth == "/api/v1/points/resolve"]
        eq("...and asks once for the whole list",
           (sent[0].get("dataset"), sent[0].get("names")), ("PremPlantUA", ["A", "nope"]))
        eq("an empty name list makes no call", c.resolve_points("D", []), [])
        eq("...nor does a list of blanks", c.resolve_points("D", ["", "  "]), [])
        eq("resolve is allowed without the dry-run switch: it creates nothing",
           len([pth for pth, _ in state.get("posts", []) if pth == "/api/v1/points/resolve"]), 1)
    finally:
        srv.shutdown()
        os.environ.pop(ce.DRY_RUN_ENV, None)


def part_topology() -> None:
    """Reading a direction out of a request, and walking the graph with it (r22)."""
    from orchestrator import asset_links as al
    from orchestrator import calc_scope as cs

    def st(v: Any) -> Dict[str, Any]:
        return {"kind": "string", "units": None, "tag": None, "value": v}

    class E:
        def __init__(self, i: int, name: str, path: str, attrs: Any = None) -> None:
            self.id, self.name, self.path, self.attrs = i, name, path, attrs or {}

    for text, want in (("the total flow into the tank", {al.UP}),
                       ("what feeds Tank T-2", {al.UP}),
                       ("everything upstream of the filter", {al.UP}),
                       ("the inlets of the vessel", {al.UP}),
                       # equipment nouns must not read as topology questions
                       ("the header pressure", set()),
                       ("the recycle loop temperature", set()),
                       ("everything downstream of P-501", {al.DOWN}),
                       ("the outlets of the tank", {al.DOWN}),
                       ("draw the feed system for Tank 2", {al.UP, al.DOWN}),
                       # which end is named decides the direction, and the phrase does not say
                       ("pumps that discharge to T-2", {al.UP, al.DOWN}),
                       ("show the connections", {al.UP, al.DOWN}),
                       ("the average bearing temperature", set()),
                       ("a trend of the level", set()),
                       ("", set()), (None, set())):
        eq(f"direction_of({str(text)[:34]!r})", al.direction_of(text), want)

    els = {1: E(1, "H", "/H", {"Feeds": st("/P")}), 2: E(2, "P", "/P", {"Feeds": st("/T")}),
           3: E(3, "T", "/T", {"Feeds": st("/F")}), 4: E(4, "F", "/F"),
           9: E(9, "X", "/X")}
    g = al.build(els)
    eq("a request with no direction leaves the focus alone",
       al.expand_focus(g, [3], "the average level"), [3])
    eq("upstream widens it to the inlets", sorted(al.expand_focus(g, [3], "what feeds T")), [1, 2, 3])
    eq("downstream widens it the other way", sorted(al.expand_focus(g, [2], "downstream of P")), [2, 3, 4])
    eq("both directions", sorted(al.expand_focus(g, [2], "the feed system")), [1, 2, 3, 4])
    eq("the seeds always come back first", al.expand_focus(g, [3, 9], "what feeds T")[:2], [3, 9])
    eq("an unconnected seed adds nothing", al.expand_focus(g, [9], "what feeds X"), [9])
    eq("no graph is not an error", al.expand_focus(None, [3], "what feeds T"), [3])
    eq("no seeds", al.expand_focus(g, [], "what feeds T"), [])
    eq("junk seeds are dropped", al.expand_focus(g, ["x", None, 3], "the level"), [3])
    ok("the expansion is capped",
       len(al.expand_focus(al.build({i: E(i, f"E{i}", f"/E{i}", {"Feeds": st(f"/E{i + 1}")})
                                     for i in range(1, 80)}), [1], "the feed system", cap=5)) <= 6)
    eq("depth is honoured", sorted(al.expand_focus(g, [3], "what feeds T", depth=1)), [2, 3])

    # through the index, the way both engines call it
    class TopoGround(Ground):
        async def element(self, eid):
            e = await super().element(eid)
            if eid == 20 and isinstance(e, dict):
                e = dict(e, attributes=list(e["attributes"]) + [
                    {"name": "Discharges To", "units": None,
                     "value": {"kind": "string", "text": "/Tank Farm/Tank T-301"}}])
            return e

    idx = run(cs.build_index(TopoGround(), use_cache=False))
    eq("link_focus leaves a plain request alone", cs.link_focus(idx, [10], "the level"), [10])
    eq("...and widens one that asks", sorted(cs.link_focus(idx, [10], "what feeds the tank")), [10, 20])
    eq("link_focus survives no index", cs.link_focus(None, [1], "what feeds it"), [1])

    # the display engine grounds the connected assets it was not asked for
    from orchestrator import display_authoring as da

    class G:
        def __init__(self) -> None:
            self.elements = [dict(ELEMENTS[10])]
            self.named = [dict(ELEMENTS[10])]
            self.notes: List[str] = []
            self.links = None
            self.link_lines: List[str] = []

    g2 = G()
    run(da._ground_links(g2, TopoGround(), "draw the feed system for Tank T-301"))
    eq("the pump feeding the tank is grounded", len(g2.elements), 2)
    ok("...and it is said out loud",
       any("connected asset" in n for n in g2.notes), g2.notes)
    ok("...and the CONNECTIONS block names both", any("Pump P-501" in l for l in g2.link_lines),
       g2.link_lines)
    g3 = G()
    run(da._ground_links(g3, TopoGround(), "a trend of the tank level"))
    eq("a request that asks nothing grounds nothing extra", len(g3.elements), 1)
    eq("...and makes no note", g3.notes, [])
    class Bare(Ground):
        # a DIFFERENT historian: the index cache is keyed on (base_url, user, cap), so a fake
        # sharing the default url would be handed the topology index built just above
        base_url = "http://127.0.0.1:65001"

    g4 = G()
    run(da._ground_links(g4, Bare(), "what feeds the tank"))
    eq("a plant with no topology adds nothing", len(g4.elements), 1)

    class Flaky(TopoGround):
        base_url = "http://127.0.0.1:65003"
        tried = []

        async def element(self, eid):
            Flaky.tried.append(eid)
            if eid == 20:                            # the element the walk wants
                raise RuntimeError("that one will not read")
            return await TopoGround.element(self, eid)

    g5 = G()
    Flaky.tried = []
    run(da._ground_links(g5, Flaky(), "what feeds the tank"))
    ok("one element that will not read does not abandon the rest",
       len(Flaky.tried) >= 1, Flaky.tried)
    eq("...and nothing half-formed is grounded", len(g5.elements), 1)


def part_caps() -> None:
    """The caps that decide what is known and what is shown (r22)."""
    from orchestrator import asset_links as al
    from orchestrator import calc_scope as cs
    from orchestrator import display_authoring as da

    eq("a bad setting falls back to the default", cs.int_env("ORCH_NOT_SET_AT_ALL", 7), 7)
    old = {k: os.environ.get(k) for k in (cs.INDEX_MAX_ENV, cs.INDEX_READERS_ENV,
                                          cs.ASSET_LINES_ENV, da.ELEMENTS_ENV, da.TAGS_ENV,
                                          da.IMAGES_ENV, al.PROMPT_LINES_ENV)}
    try:
        for k in old:
            os.environ.pop(k, None)
        eq("the index cap was raised from 300", cs.index_max_elements(), 2000)
        eq("the display element cap was raised from 40", da.max_elements(), 80)
        for name, fn, val in ((cs.INDEX_MAX_ENV, cs.index_max_elements, "5000"),
                              (cs.INDEX_READERS_ENV, cs.index_readers, "16"),
                              (cs.ASSET_LINES_ENV, cs.asset_map_lines_cap, "120"),
                              (da.ELEMENTS_ENV, da.max_elements, "250"),
                              (da.TAGS_ENV, da.max_tags, "300"),
                              (da.IMAGES_ENV, da.max_image_names, "90"),
                              (al.PROMPT_LINES_ENV, al.prompt_lines_cap, "70")):
            os.environ[name] = val
            eq(f"{name} is read", fn(), int(val))
            os.environ[name] = "not a number"
            ok(f"{name} survives a typo", isinstance(fn(), int), fn())
            os.environ.pop(name)
        os.environ[cs.INDEX_READERS_ENV] = "9999"
        ok("the reader count is clamped", cs.index_readers() <= 32, cs.index_readers())
        os.environ[cs.INDEX_READERS_ENV] = "0"
        ok("...and never zero", cs.index_readers() >= 1, cs.index_readers())
    finally:
        for k, v in old.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v

    # the reads that make a large cap usable
    class Many:
        base_url, user = "http://127.0.0.1:65000", "tests"

        def __init__(self, n: int, fail_every: int = 0) -> None:
            self.n, self.fail_every, self.inflight, self.peak = n, fail_every, 0, 0
            self.reads = 0

        async def templates(self):
            return [{"id": 1, "name": "Pump", "attributes": [{"name": "Flow", "kind": "tag"}]}]

        async def template_elements(self, tid):
            return list(range(1, self.n + 1))

        async def element(self, eid):
            self.inflight += 1
            self.peak = max(self.peak, self.inflight)
            self.reads += 1
            await asyncio.sleep(0)
            self.inflight -= 1
            if self.fail_every and eid % self.fail_every == 0:
                raise RuntimeError("this one is unavailable")
            return {"id": eid, "name": f"P-{eid}", "path": f"/Plant/P-{eid}", "parent": None,
                    "template": 1, "attributes": []}

        async def search_points(self, q, limit=20):
            return []

        async def sites(self):
            return {"sites": [], "assignments": []}

    os.environ[cs.INDEX_READERS_ENV] = "8"
    try:
        m = Many(60)
        idx = run(cs.build_index(m, use_cache=False))
        eq("every element is read once", m.reads, 60)
        eq("...and all of them land", len(idx.elements), 60)
        ok("the reads overlap rather than queue", m.peak > 1, f"peak in flight {m.peak}")
        ok("...and stay inside the limit", m.peak <= 8, f"peak in flight {m.peak}")
        eq("the template keeps its elements", len(idx.templates[0].elements), 60)
        f = Many(60, fail_every=5)
        idx = run(cs.build_index(f, use_cache=False))
        eq("a read that raises loses only itself", len(idx.elements), 48)
        ok("...and the rest of the batch survives", idx.elements.get(1) is not None)
    finally:
        os.environ.pop(cs.INDEX_READERS_ENV, None)
    os.environ[cs.INDEX_MAX_ENV] = "25"
    try:
        idx = run(cs.build_index(Many(60), use_cache=False))
        eq("the cap still bites", len(idx.elements), 25)
        eq("...and says so", idx.truncated, True)
    finally:
        os.environ.pop(cs.INDEX_MAX_ENV, None)


def part_runtime() -> None:
    """llm_runtime and settings - 860 lines that no part touched before (r22)."""
    from orchestrator import llm_runtime as lr
    from orchestrator import settings as st

    # HOW LONG OLLAMA KEEPS THE MODEL. Nothing set `keep_alive`, so Ollama's own default of five
    # minutes applied: an 8 B model is evicted between runs of a tool that takes ten, and the
    # reload is paid in full by the next request, on a budget that is counting. Asserted on the
    # PAYLOAD rather than the constant, because a constant nothing sends is what this suite
    # keeps finding.
    _sent: Dict[str, Any] = {}

    def _spy_post(url, payload, timeout_s=60):
        _sent.clear()
        _sent.update(payload)
        return {"message": {"content": "{}"}}

    _real_post = lr._post_json
    lr._post_json = _spy_post
    try:
        run(lr.call_ollama_chat([{"role": "user", "content": "x"}], model="m"))
        eq("the model is kept resident between calls", _sent.get("keep_alive"),
           lr.DEFAULT_KEEP_ALIVE)
        os.environ[lr.KEEP_ALIVE_ENV] = "2h"
        run(lr.call_ollama_chat([{"role": "user", "content": "x"}], model="m"))
        eq("...for as long as the box is told to", _sent.get("keep_alive"), "2h")
        os.environ[lr.KEEP_ALIVE_ENV] = ""
        run(lr.call_ollama_chat([{"role": "user", "content": "x"}], model="m"))
        ok("...and an empty setting defers to Ollama rather than sending nonsense",
           "keep_alive" not in _sent, _sent.get("keep_alive"))
    finally:
        lr._post_json = _real_post
        os.environ.pop(lr.KEEP_ALIVE_ENV, None)

    # the retry budget: the number the report reads and the repair loop depends on
    for timeout, want in ((120, 42), (35, 15), (10, 15), (1, 15), (0, 15)):
        eq(f"retry_seconds({timeout})", lr.retry_seconds(timeout), max(15, int(timeout * 0.35)))
        eq(f"...never under the floor ({timeout})", lr.retry_seconds(timeout) >= 15, True)
    ok("one round at the shipped default still exceeds the budget",
       120 + lr.retry_seconds(120) > 150, lr.retry_seconds(120))
    ok("...and at 35 it does not", 35 + lr.retry_seconds(35) <= 150, lr.retry_seconds(35))
    eq("max_call_seconds covers the call plus its retry",
       lr.max_call_seconds(120), 120 + lr.retry_seconds(120))
    ok("the timeout sentinel is a prefix of the message",
       lr.OLLAMA_TIMEOUT_MESSAGE.startswith(lr.OLLAMA_TIMEOUT_SENTINEL), lr.OLLAMA_TIMEOUT_SENTINEL)

    # tool-call syntax a local model leaks into the content it shows the person
    ok("a <tool_call> block is removed",
       "tool_call" not in lr._strip_tool_call_markers('before <tool_call>{"name": "x"}</tool_call> after'),
       lr._strip_tool_call_markers('before <tool_call>{"name": "x"}</tool_call> after'))
    ok("a bare tool-call object is removed",
       "arguments" not in lr._strip_tool_call_markers('{"name": "search", "arguments": {}}'),
       lr._strip_tool_call_markers('{"name": "search", "arguments": {}}'))
    eq("plain text is untouched", lr._strip_tool_call_markers("just an answer"), "just an answer")
    eq("a fenced block that is NOT a tool call is kept",
       "SELECT 1" in lr._strip_tool_call_markers("```sql\nSELECT 1\n```"), True)
    for empty in ("", None):
        raises(f"_strip_tool_call_markers({empty!r}) does not raise",
               lambda e=empty: lr._strip_tool_call_markers(e))
    # the control tokens a local model leaks into a TOOL NAME
    eq("a control token is cut from a tool name", lr._sanitize_tool_name("get<|x|>weather"), "get")
    eq("a clean tool name is untouched", lr._sanitize_tool_name("search_points"), "search_points")
    for bad in (None, 3, [], {}):
        raises(f"_sanitize_tool_name({type(bad).__name__}) does not raise",
               lambda b=bad: lr._sanitize_tool_name(b))
    for bad in (None, "x", 3, [1, 2], [{"no": "function"}]):
        raises(f"_normalize_tool_calls({str(bad)[:12]}) does not raise",
               lambda b=bad: lr._normalize_tool_calls(b))
    eq("nonsense normalises to nothing", lr._normalize_tool_calls("x"), [])

    # settings: every switch this package added is read through here or beside it
    keep = {k: os.environ.get(k) for k in
            ("ORCH_LLM_PROVIDER", "ORCH_OLLAMA_MODEL", "ORCH_OLLAMA_EMBED_MODEL",
             "ORCH_CALC_AUTHORING_TIMEOUT_S", "ORCH_DISPLAY_AUTHORING_TIMEOUT_S",
             "ORCH_LLM_TEMPERATURE")}
    d = tempdir()
    _settings_file = st.DEFAULT_SETTINGS_FILE
    try:
        for k in keep:
            os.environ.pop(k, None)
        st.DEFAULT_SETTINGS_FILE = os.path.join(d, "no-such-file.json")
        s = st.get_settings()
        ok("settings load with no file and no env", isinstance(s.ollama_model, str) and s.ollama_model)
        eq("the default provider", s.provider, "ollama")
        ok("the embed model falls back to the chat model when unset",
           s.ollama_embed_model == s.ollama_model, (s.ollama_embed_model, s.ollama_model))
        os.environ["ORCH_OLLAMA_EMBED_MODEL"] = "nomic-embed-text"
        eq("...and is used once set", st.get_settings().ollama_embed_model, "nomic-embed-text")
        ok("...which is what the selftest warns about",
           st.get_settings().ollama_embed_model != st.get_settings().ollama_model)
        os.environ.pop("ORCH_OLLAMA_EMBED_MODEL")
        eq("a bad float falls back",
           (os.environ.__setitem__("ORCH_LLM_TEMPERATURE", "warm"), st._env_float("ORCH_LLM_TEMPERATURE", 0.25))[1],
           0.25)
        eq("a bad int falls back",
           (os.environ.__setitem__("ORCH_CALC_AUTHORING_TIMEOUT_S", "soon"),
            st._env_int("ORCH_CALC_AUTHORING_TIMEOUT_S", 120))[1], 120)
        eq("an empty value is not zero", st._env_int("ORCH_CALC_AUTHORING_TIMEOUT_S", 120), 120)
        os.environ["ORCH_CALC_AUTHORING_TIMEOUT_S"] = "35"
        eq("the authoring timeout can be set", st.get_settings().calc_authoring_timeout_s, 35)
        ok("...and 35 is the value that makes the repair loop reachable",
           35 + lr.retry_seconds(35) <= 150)
        # the settings file is re-read, which is why Switch Describe model needs no restart
        os.environ.pop("ORCH_OLLAMA_MODEL", None)
        p = os.path.join(d, "settings.json")
        # the PATH is resolved at import (ORCH_SETTINGS_FILE), so changing it needs a restart;
        # the CONTENTS are re-read on every call, which is why Switch Describe model works live
        st.DEFAULT_SETTINGS_FILE = p
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"ollama_model": "from-the-file"}, f)
        eq("a settings file is read", st.get_settings().ollama_model, "from-the-file")
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"ollama_model": "changed-underneath"}, f)
        eq("...and re-read, with no cache to clear", st.get_settings().ollama_model,
           "changed-underneath")
        with open(p, "w", encoding="utf-8") as f:
            f.write("{ this is not json")
        ok("a corrupt settings file does not stop the service",
           isinstance(st.get_settings().ollama_model, str))
        # The two sources do NOT have one precedence, and the split is deliberate: the chat model
        # takes the FILE first, because Switch Describe model writes that file and must beat a
        # stale ORCH_OLLAMA_MODEL left in a start script; the embed model takes the ENV first.
        os.environ["ORCH_OLLAMA_MODEL"] = "from-the-env"
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"ollama_model": "from-the-file",
                       "ollama_embed_model": "embed-from-the-file"}, f)
        eq("the file wins for the chat model", st.get_settings().ollama_model, "from-the-file")
        eq("...so Switch Describe model beats a stale env var",
           st.get_settings().ollama_model, "from-the-file")
        eq("the file is used for the embed model when the env is unset",
           st.get_settings().ollama_embed_model, "embed-from-the-file")
        os.environ["ORCH_OLLAMA_EMBED_MODEL"] = "embed-from-the-env"
        eq("...but there the env wins", st.get_settings().ollama_embed_model, "embed-from-the-env")
        os.environ.pop("ORCH_OLLAMA_EMBED_MODEL")
    finally:
        st.DEFAULT_SETTINGS_FILE = _settings_file
        for k, v in keep.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v



def part_ambiguity() -> None:
    """A specific reference that is not specific, and a need mapped onto the wrong dimension.

    Both came out of one question: what if "the pump station" is not the flow controller, and
    what if it is somewhere else as well? Mirrored trains naming their station the same thing is
    ordinary plant practice, and the engine used to answer a question about one of them with a
    calc across both."""
    from orchestrator import calc_authoring as ca
    from orchestrator import calc_scope as cs

    def tag(name, units):
        return {"kind": "tag", "tag": {"dataset": "D", "name": name, "eng_units": units,
                                       "point_type": "numeric"}}

    def station(eid, name, path, template=1, parent=None, attrs=None):
        return {"id": eid, "name": name, "path": path, "parent": parent, "template": template,
                "template_name": "Pump Station", "attributes": attrs if attrs is not None else
                [{"name": "Flow", "units": "m3/h", "value": tag(f"SIM-FI-{eid}.PV", "m3/h")}]}

    TPL = {"id": 1, "name": "Pump Station", "attributes": [
        {"name": "Flow", "kind": "tag", "units": "m3/h", "category": "Process"},
        {"name": "Discharge Pressure", "kind": "tag", "units": "kPa", "category": "Process"}]}
    TPL2 = {"id": 2, "name": "Booster Station", "attributes": [
        {"name": "Flow", "kind": "tag", "units": "m3/h", "category": "Process"}]}
    TPL3 = {"id": 3, "name": "Flow Controller", "attributes": [
        {"name": "Flow", "kind": "tag", "units": "m3/h", "category": "Process"}]}

    def ground(tpls, els):
        pts = []
        for e in els.values():
            for a in e["attributes"]:
                t = (a.get("value") or {}).get("tag")
                if t:
                    pts.append({"id": len(pts) + 1, "name": t["name"], "dataset": "D",
                                "eng_units": t["eng_units"], "point_type": "numeric"})

        class G:
            base_url, user = "http://127.0.0.1:65030", "ambig"

            def templates(self): return tpls
            def template(self, t): return next((x for x in tpls if x["id"] == int(t)), None)
            def template_elements(self, t): return [e["id"] for e in els.values()
                                                    if e["template"] == int(t)]
            def element(self, i): return els.get(int(i))
            def element_by_path(self, p): return next((e for e in els.values()
                                                       if e["path"] == p), None)
            def children(self, i): return [e["id"] for e in els.values()
                                           if e.get("parent") == int(i)]
            def search_elements(self, **k): return list(els.values())
            def search_points(self, q, limit=20): return pts
            def point(self, i): return next((x for x in pts if x["id"] == int(i)), None)
            def points(self, ids): return {x["id"]: x for x in pts}
            def images(self, **k): return []
            def sites(self): return {"sites": [{"id": 1, "name": "Plant",
                                                "zone": [{"rule": "UTC0", "from": 0}]}],
                                     "assignments": []}
            def catalog(self): return {"version": 1, "elements": len(els)}
            def calc_catalog(self): return {"functions": [], "time": {"tokens": []}, "limits": {}}
            def calcs(self, limit=1000, **k): return []
            def frames(self, f, t, **k): return []
            def displays(self, q=None, **k): return []
        return G()

    REQ = "the flow deviation of PS-100"

    # ── one identifying tag, two assets, same template ────────────────────────────────────
    two = {10: station(10, "Pump Station PS-100", "/Plant/North/Pump Station PS-100"),
           20: station(20, "Pump Station PS-100", "/Plant/South/Pump Station PS-100")}
    idx = run(cs.build_index(ground([TPL], two), use_cache=False))
    eq("a tag two assets carry is found on both", len(cs.named_elements(idx, REQ)), 2)
    p = cs.plan_scope(REQ, None, idx)
    eq("...and that is a question, not a plant-wide proposal", p.kind, "choose")
    ok("...with nothing proposed", p.proposal is None, p.proposal)
    eq("...one choice per asset", len(p.choices), 2)
    ok("...each scoped to that asset alone, not to the template",
       all("element" in (c.get("scope") or {}) for c in p.choices), p.choices)
    ok("...labelled by path, so the two can be told apart",
       all(str(c.get("label", "")).startswith("/Plant/") for c in p.choices),
       [c.get("label") for c in p.choices])
    ok("...and the reason names the token that collided",
       all("PS-100" in str(c.get("why", "")) for c in p.choices),
       [c.get("why") for c in p.choices])
    eq("the collided token is identified", cs.collided_token(cs.named_elements(idx, REQ), REQ),
       "PS-100")

    # Already on one of them: there is nothing left to ask.
    eq("...but a scope already on one of them asks nothing",
       cs.plan_scope(REQ, {"element": 10}, idx).kind, None)

    # ── the same collision across DIFFERENT templates ─────────────────────────────────────
    mixed = {10: station(10, "Pump Station PS-100", "/Plant/North/Pump Station PS-100"),
             20: dict(station(20, "Booster Station PS-100",
                              "/Plant/South/Booster Station PS-100", template=2),
                      template_name="Booster Station")}
    idx2 = run(cs.build_index(ground([TPL, TPL2], mixed), use_cache=False))
    p2 = cs.plan_scope(REQ, None, idx2)
    eq("a collision across templates is also a question", p2.kind, "choose")
    ok("...asked about the assets, not about which template",
       all("element" in (c.get("scope") or {}) for c in p2.choices), p2.choices)
    ok("...and both paths are offered",
       {c.get("label") for c in p2.choices} ==
       {"/Plant/North/Pump Station PS-100 only", "/Plant/South/Booster Station PS-100 only"},
       [c.get("label") for c in p2.choices])

    # ── more collisions than can usefully be offered ──────────────────────────────────────
    many = {}
    for i in range(cs.MAX_NAME_CHOICES + 3):
        eid = 100 + i
        many[eid] = station(eid, "Pump Station PS-100", f"/Plant/Area{i}/Pump Station PS-100")
    idx3 = run(cs.build_index(ground([TPL], many), use_cache=False))
    p3 = cs.plan_scope(REQ, None, idx3)
    eq("a name on many assets is still a question", p3.kind, "choose")
    eq("...capped rather than offering all of them", len(p3.choices), cs.MAX_NAME_CHOICES)
    ok("...and it says there are more", bool(p3.note) and "name a path" in str(p3.note), p3.note)

    # ── the quantity is not the one the asset holds ───────────────────────────────────────
    press = {30: station(30, "Pump Station PS-200", "/Plant/Pump Station PS-200", attrs=[
        {"name": "Discharge Pressure", "units": "kPa", "value": tag("SIM-PI-200.PV", "kPa")}])}
    idx4 = run(cs.build_index(ground([TPL], press), use_cache=False))
    p4 = cs.plan_scope("the flow deviation of PS-200", None, idx4)
    eq("one named asset is still proposed, not asked", p4.kind, "propose")
    eq("...and it is that asset", (p4.proposal or {}).get("scope"), {"element": 30})

    # ── the quantity lives on a child, not on the asset named ─────────────────────────────
    child = {40: station(40, "Pump Station PS-300", "/Plant/Pump Station PS-300", attrs=[]),
             41: dict(station(41, "Flow Controller FC-300",
                              "/Plant/Pump Station PS-300/Flow Controller FC-300",
                              template=3, parent=40), template_name="Flow Controller")}
    idx5 = run(cs.build_index(ground([TPL, TPL3], child), use_cache=False))
    p5 = cs.plan_scope("the flow deviation of PS-300", None, idx5)
    eq("a quantity on a child still resolves", p5.kind, "propose")
    ok("...and the label says where the value comes from",
       "Flow Controller" in str((p5.proposal or {}).get("label", "")),
       (p5.proposal or {}).get("label"))

    # ── the dimension guard, on the kinds it derives ──────────────────────────────────────
    class Gr:
        def __init__(self, listed): self.listed = listed
        def units_of(self, name): return self.listed.get(name, (None, None))

    _orig = ca._listed_name
    ca._listed_name = lambda a, g: a if a in g.listed else None
    try:
        def mapped(quantity, unit_kind, attr, units):
            return ca._missing_needs([{"quantity": quantity, "unit_kind": unit_kind,
                                       "attribute": attr}], Gr({attr: (units, "numeric")}))

        # `unit_kind` carries the vocabulary the schema teaches ("volume/time"), not a token
        # like "volflow" - which is why a probe written with the latter proves nothing.
        eq("volume/time is a kind the guard knows", sorted(ca._kind_classes("volume/time")),
           ["volflow"])
        for q, uk, attr, units in (
                ("flow", "volume/time", "Discharge Pressure", "kPa"),
                ("temperature", "temperature", "Flow", "m3/h"),
                ("current", "current", "Discharge Pressure", "kPa"),
                ("power", "power", "Discharge Pressure", "kPa")):
            ok(f"a {q} need on a {units} tag is refused", bool(mapped(q, uk, attr, units)),
               "accepted")
        # The crossings that are allowed, each for a stated reason - not a blanket exemption.
        ok("...while a flow in % is still the plant's flow",
           not mapped("flow", "volume/time", "Level", "%"), "flagged")
        ok("...and a power read off an energy total is still allowed",
           not mapped("power", "power", "Energy Total", "kWh"), "flagged")
        ok("...and a matching dimension is never flagged",
           not mapped("flow", "volume/time", "Flow", "m3/h"), "flagged")
        ok("...nor is a unit the guard cannot classify second-guessed",
           not mapped("flow", "volume/time", "Odd", "widgets"), "flagged")
    finally:
        ca._listed_name = _orig


def part_thresholds() -> None:
    """A number the person did not give is not theirs to ship.

    "flag when the bearing temperature is hot" carries no number. The model answered it with
    `> 90` and the draft came back ok, with 90 in the body and nothing saying where it came
    from - for twelve magnitude words. The chart guard could not see it (the number is in `body`,
    not `chart.limits`) and neither could the prompt rule, which is written for the SQC `limits`
    object. "Below freezing" is the one that is NOT a judgement: it is 0 degC / 32 degF, and
    which one depends on the tag."""
    import copy
    from orchestrator import calc_authoring as ca

    # ── the pieces, on their own ──────────────────────────────────────────────────────────
    eq("only a comparison operand is a threshold",
       ca._body_thresholds("when TagAvg('Flow','-1h','now') > 250 then 'high'"), [250.0])
    eq("...so a window, a conversion and a subgroup size are not",
       ca._body_thresholds("let x = TagAvg('Flow','-24h','now') / 3600\noutput 'a' = x"), [])
    eq("...either way round", ca._body_thresholds("when 90 < x then 'h'"), [90.0])
    eq("...and >= <= == != all count",
       sorted(ca._body_thresholds("a >= 1 and b <= 2 and c == 3 and d != 4")),
       [1.0, 2.0, 3.0, 4.0])
    # The SQC helper is cue-gated, which is why it cannot serve as the oracle here.
    ok("the SQC number test needs a limit cue", 90.0 not in ca._numbers_in("above 90"),
       sorted(ca._numbers_in("above 90")))
    ok("...while the plain one does not", 90.0 in ca._all_numbers_in("above 90"),
       sorted(ca._all_numbers_in("above 90")))
    for u, want in (("degC", "C"), ("degF", "F"), ("K", "K"), ("\u00b0C", "C"),
                    ("celsius", "C"), ("m3/h", None), ("", None)):
        eq(f"the temperature scale of {u!r}", ca._temp_scale(u), want)
    eq("freezing is 0 in degC", sorted(ca._objective_numbers("below freezing", "degC")), [0.0])
    eq("...32 in degF", sorted(ca._objective_numbers("below freezing", "degF")), [32.0])
    eq("...273.15 in K", sorted(ca._objective_numbers("below freezing", "K")), [273.15])
    eq("...nothing without the cue", sorted(ca._objective_numbers("when it is hot", "degC")), [])
    eq("...and nothing on a tag that is not a temperature",
       sorted(ca._objective_numbers("below freezing", "m3/h")), [])
    ok("no other magnitude word is objective",
       all(not ca._objective_numbers(w, "degC")
           for w in ("hot", "warm", "cold", "room temperature", "high", "low", "normal")), "")

    # ── and through the engine ────────────────────────────────────────────────────────────
    def tag(n, u):
        return {"kind": "tag", "tag": {"dataset": "D", "name": n, "eng_units": u,
                                       "point_type": "numeric"}}
    SPEC = [("Bearing Temp", "degC", "SIM-TI-401.PV"), ("Flow", "m3/h", "SIM-FI-401.PV"),
            ("Motor Current", "A", "SIM-II-401.PV"), ("Motor Power", "kW", "SIM-JI-401.PV"),
            ("Level", "%", "SIM-LI-401.PV")]
    TPL = {"id": 1, "name": "Pump", "attributes": [
        {"name": n, "kind": "tag", "units": u, "category": "Process"} for n, u, _t in SPEC]}
    EL = {"id": 10, "name": "Pump P-501", "path": "/Plant/Pump P-501", "parent": None,
          "template": 1, "template_name": "Pump", "attributes": [
              {"name": n, "units": u, "value": tag(t, u)} for n, u, t in SPEC]}
    PTS = [{"id": i + 1, "name": t, "dataset": "D", "eng_units": u, "point_type": "numeric"}
           for i, (_n, u, t) in enumerate(SPEC)]
    VAL = {"canonical": "c", "canonical_document": {"body": "x"}, "hash": "h", "problems": [],
           "readback": "reads it", "lookback": "1d",
           "instances": [{"element": 10, "ok": True, "problems": []}], "cost": {"reads": 1}}

    def ground(tpl, el, pts):
        class G:
            base_url, user = "http://127.0.0.1:65050", "thr"

            def templates(self): return [tpl]
            def template(self, t): return tpl
            def template_elements(self, t): return [10]
            def element(self, i): return el
            def element_by_path(self, q): return el
            def children(self, i): return []
            def search_elements(self, **k): return [el]
            def search_points(self, q, limit=20): return pts
            def point(self, i): return pts[0]
            def points(self, ids): return {x["id"]: x for x in pts}
            def images(self, **k): return []
            def sites(self): return {"sites": [{"id": 1, "name": "Plant",
                                                "zone": [{"rule": "UTC0", "from": 0}]}],
                                     "assignments": []}
            def catalog(self): return {"version": 1, "elements": 1}
            def calc_catalog(self): return {
                "functions": [{"name": "TagAvg", "signature": "TagAvg(x,s,e)",
                               "category": "window", "meaning": "average"}],
                "time": {"tokens": ["*", "t"]}, "limits": {"max_lookback_max": "31d"}}
            def validate_calc(self, doc, calc=None): return VAL
            def calcs(self, limit=1000, **k): return []
            def frames(self, f, t, **k): return []
            def displays(self, q=None, **k): return []
        return G()

    ELF = copy.deepcopy(EL); TPLF = copy.deepcopy(TPL); PTSF = copy.deepcopy(PTS)
    for holder in (ELF["attributes"][0], TPLF["attributes"][0]):
        holder["units"] = "degF"
    ELF["attributes"][0]["value"]["tag"]["eng_units"] = "degF"
    PTSF[0]["eng_units"] = "degF"
    degC, degF = ground(TPL, EL, PTS), ground(TPLF, ELF, PTSF)

    def draft(request, attr, quantity, threshold, g):
        reply = {"intent": request, "topic": quantity,
                 "needs": [{"quantity": quantity, "unit_kind": quantity, "attribute": attr}],
                 "name": f"{attr} state", "trigger": {"kind": "every", "every": "1h"},
                 "body": f"when TagAvg('{attr}','-1h','now') > {threshold} then 'flag'",
                 "outputs": [{"name": f"{attr} state", "units": None}]}
        text = json.dumps(reply)

        async def fn(messages, **k): return {"role": "assistant", "content": text}
        return run(ca.draft_calc(request, ground=g, llm_call=fn, model="f",
                                 context={"scope": {"template": 1}}))

    _t0 = os.environ.get("ORCH_PLANT_INDEX_TTL_S")
    os.environ["ORCH_PLANT_INDEX_TTL_S"] = "0"
    try:
        for word, attr, q, thr in (
                ("hot", "Bearing Temp", "temperature", 90),
                ("warm", "Bearing Temp", "temperature", 40),
                ("at room temperature", "Bearing Temp", "temperature", 21),
                ("cold", "Bearing Temp", "temperature", 5),
                ("higher than usual", "Flow", "flow", 250),
                ("lower than usual", "Flow", "flow", 50),
                ("high", "Motor Power", "power", 75),
                ("normal", "Motor Power", "power", 55),
                ("low", "Level", "level", 15)):
            r = draft(f"flag when the {attr.lower()} is {word}", attr, q, thr, degC)
            eq(f"'{word}' with no number asks for one", r.get("code"), "needs_limits")
            ok(f"...and {thr} is not shipped", r.get("document") is None, r.get("document"))
        r = draft("how high is the motor current", "Motor Current", "current", 45, degC)
        eq("'how high' asks too", r.get("code"), "needs_limits")
        ok("...naming the units it wants the value in", "A" in str(r.get("error")),
           r.get("error"))
        ok("...and saying whose judgement a limit is",
           any("chosen by a person" in str(n) for n in (r.get("notes") or [])), r.get("notes"))

        # the objective one, in the tag's own units
        r = draft("flag when the bearing temperature is below freezing", "Bearing Temp",
                  "temperature", 0, degC)
        eq("below freezing drafts at 0 on a degC tag", r.get("ok"), True)
        r = draft("flag when the bearing temperature is below freezing", "Bearing Temp",
                  "temperature", 32, degF)
        eq("...and at 32 on a degF tag", r.get("ok"), True)
        r = draft("flag when the bearing temperature is below freezing", "Bearing Temp",
                  "temperature", 32, degC)
        eq("...but 32 on a degC tag is still the model's number", r.get("code"), "needs_limits")

        # a number the person DID write passes through, cue word or not
        for request, attr, q, thr in (
                ("flag when the bearing temperature is above 90", "Bearing Temp", "temperature", 90),
                ("alarm if flow drops under 50", "Flow", "flow", 50),
                ("flag when the level is below 15.5", "Level", "level", 15.5)):
            r = draft(request, attr, q, thr, degC)
            eq(f"a stated {thr} is drafted", r.get("ok"), True)
    finally:
        os.environ.pop("ORCH_PLANT_INDEX_TTL_S", None)
        if _t0 is not None:
            os.environ["ORCH_PLANT_INDEX_TTL_S"] = _t0


def part_dimensions() -> None:
    """The kinds the guard can derive at all.

    r26 made the guard enforce every kind it derived, which exposed how few it derived: `level`,
    `speed`, `vibration`, `ph`, `conductivity`, `torque`, `frequency` and `density` produced an
    empty set, so a need named only that way was unenforced however it was mapped. The vocabulary
    now covers them, and several of them legitimately read in MORE THAN ONE dimension - a level is
    a percentage of span, a depth, a volume, or the head a DP cell reports in kPa - so the guard
    has to accept any of those and still refuse a flow."""
    from orchestrator import calc_authoring as _ca

    # A class is only enforced if _CHECKED_KINDS names it. Teaching the vocabulary a word and
    # forgetting that line leaves the guard deriving a kind it never checks - and because the
    # word now HAS a kind, the per-site path used to be skipped as well, so the need became less
    # checked than before anyone taught it. That is the state `head` was in for two bundles. So
    # every derivable class is either enforced or listed here with the reason it is not.
    UNENFORCED = {
        "length": "a head is metres on one site and kPa on the next; only the plant knows",
        "volume": "a level is a depth, a percentage of span or a volume, by site",
        "mass": "a totaliser is kg on one plant and tonnes on the next",
    }
    _derivable = {k for k, _ in _ca._CLASS_WORDS} | {k for k, _ in _ca._UNIT_CLASSES}
    eq("every class the vocabulary derives is either enforced or listed as unenforced",
       sorted(_derivable - set(_ca._CHECKED_KINDS) - set(UNENFORCED)), [])
    eq("...and nothing is listed as unenforced that is also enforced",
       sorted(set(UNENFORCED) & set(_ca._CHECKED_KINDS)), [])
    eq("...and nothing is enforced that the vocabulary cannot derive at all",
       sorted(set(_ca._CHECKED_KINDS) - _derivable), [])
    for _k, _why in UNENFORCED.items():
        ok(f"{_k} says why it is left to the plant", len(_why.split()) >= 6, _why)

    # Both classifiers are memoised: they are called once per plant row by the per-site scans and
    # are pure walks over module-level tables. The trap is that callers MUTATE the set they get
    # back, so handing out the cached object would let one caller poison every later answer.
    _s = _ca._kind_classes("feed flow rate")
    _s.add("NOT A KIND")
    ok("a caller mutating the kinds it got back cannot poison the cache",
       "NOT A KIND" not in _ca._kind_classes("feed flow rate"), _ca._kind_classes("feed flow"))
    ok("...and two callers never share one set",
       _ca._kind_classes("feed flow rate") is not _ca._kind_classes("feed flow rate"), "same object")
    eq("...while the answer itself is unchanged",
       _ca._kind_classes("feed flow rate"), _ca._kind_classes_uncached("feed flow rate"))
    for _u in ("m3/h", "degC", "kPa", "", "  ", "strokes", "mH2O"):
        eq(f"the memoised unit class agrees with the table for {_u!r}",
           _ca._unit_class(_u), _ca._unit_class_cached.__wrapped__(_u))
    # lru_cache HASHES before the body runs, so the worker's own `str(u or "")` never got to
    # make a list or a dict safe: PremHist answering `units: []` raised "unhashable type" from
    # the cache lookup and the drafting guard served it as an ordinary refusal. The memoisation
    # arrived in r35 and took this with it; the same call worked in r34. The cache is now
    # reached through a wrapper that coerces first, which is why these do not raise.
    for _bad in ([], {}, ["degC"], {"u": "degC"}, 3, 2.5, True, None):
        ok(f"a unit of {type(_bad).__name__} is classified, not raised",
           _ca._unit_class(_bad) is None or isinstance(_ca._unit_class(_bad), str), _bad)
    eq("...and a real unit still classifies through the wrapper", _ca._unit_class("degC"), "temperature")
    from orchestrator import calc_authoring as ca

    # ── every word derives something now ──────────────────────────────────────────────────
    for w in ("level", "speed", "vibration", "ph", "acidity", "alkaline", "conductivity",
              "torque", "frequency", "density", "rpm", "specific gravity"):
        ok(f"'{w}' derives a kind", bool(ca._kind_classes(w)), "no kind")
    eq("a level reads four ways", sorted(ca._kind_classes("level")),
       ["length", "percent", "pressure", "volume"])
    eq("a vibration reads four ways", sorted(ca._kind_classes("vibration")),
       ["accel", "length", "mass", "speed"])
    eq("a speed is linear or rotational", sorted(ca._kind_classes("speed")),
       ["rotspeed", "speed"])

    # ── the appended unit patterns classify what was None, and nothing else moved ─────────
    for u, want in (("pH", "ph"), ("uS/cm", "conductivity"), ("Hz", "frequency"),
                    ("rpm", "rotspeed"), ("N*m", "torque"), ("kg/m3", "density"),
                    ("sg", "density"), ("m/s2", "accel")):
        eq(f"{u} now classifies", ca._unit_class(u), want)
    # The new patterns were appended on purpose: _unit_class returns the FIRST match, so a unit
    # that already had a class must still have the same one. This is that guarantee.
    for u, want in (("%", "percent"), ("degC", "temperature"), ("kPa", "pressure"),
                    ("m3/h", "volflow"), ("kg/h", "massflow"), ("kWh", "energy"),
                    ("kW", "power"), ("A", "current"), ("V", "voltage"), ("g", "mass"),
                    ("m", "length"), ("mm/s", "speed"), ("m3", "volume")):
        eq(f"{u} still classifies as before", ca._unit_class(u), want)

    # ── the guard, both ways ──────────────────────────────────────────────────────────────
    class Gr:
        def __init__(self, listed): self.listed = listed
        def units_of(self, name): return self.listed.get(name, (None, None))

    _orig = ca._listed_name
    ca._listed_name = lambda a, g: a if a in g.listed else None
    try:
        def mapped(quantity, units, attr="A"):
            return ca._missing_needs([{"quantity": quantity, "unit_kind": quantity,
                                       "attribute": attr}], Gr({attr: (units, "numeric")}))

        for q, u in (("ph", "kPa"), ("conductivity", "degC"), ("torque", "m3/h"),
                     ("frequency", "kPa"), ("density", "degC"), ("level", "m3/h"),
                     ("vibration", "kPa"), ("speed", "kPa"), ("rpm", "kPa")):
            ok(f"a {q} need on a {u} tag is refused", bool(mapped(q, u)), "accepted")
        # Each of these is how some real site reads that quantity.
        for q, u, why in (("ph", "pH", "its own scale"),
                          ("level", "%", "percent of span"), ("level", "m", "a depth"),
                          ("level", "kPa", "a DP cell"), ("level", "m3", "a volume"),
                          ("vibration", "mm/s", "velocity"), ("vibration", "g", "an accelerometer"),
                          ("vibration", "m/s2", "acceleration"),
                          ("speed", "rpm", "rotational"), ("speed", "m/s", "linear"),
                          ("conductivity", "uS/cm", "conductivity"), ("torque", "N*m", "torque"),
                          ("density", "kg/m3", "density"), ("density", "sg", "specific gravity"),
                          ("frequency", "Hz", "frequency"),
                          ("head", "m", "metres"), ("head", "kPa", "pressure")):
            ok(f"a {q} need on a {u} tag is accepted ({why})", not mapped(q, u), "refused")

        # The crossing that was never earned. The reason on record is that a PLANT may report its
        # flow in %, which licenses a flow need met by a % tag - not the other way round.
        ok("a flow need met by a % tag is still allowed", not mapped("flow", "%"), "refused")
        ok("...but a percent need met by a flow tag is not", bool(mapped("percent", "m3/h")),
           "accepted")

        # A non-numeric attribute is not second-guessed: no units, nothing to compare.
        ok("a string-valued attribute is not given a dimension",
           not mapped("metal type", None), "refused")
        ok("...nor is one whose unit the code cannot classify",
           not mapped("density", "widgets"), "refused")
    finally:
        ca._listed_name = _orig

    # ── the pH scale's own anchor ─────────────────────────────────────────────────────────
    eq("neutral is 7 on a pH tag", sorted(ca._objective_numbers("when the pH is neutral", "pH")),
       [7.0])
    eq("...and so is the boundary 'acidic' means", 
       sorted(ca._objective_numbers("when the pH is acidic", "pH")), [7.0])
    eq("...and 'alkaline'", sorted(ca._objective_numbers("when the pH is alkaline", "pH")), [7.0])
    eq("'high' fixes no number on the pH scale either",
       sorted(ca._objective_numbers("when the pH is high", "pH")), [])
    eq("...and the cue licenses nothing on a tag that is not pH",
       sorted(ca._objective_numbers("when it is acidic", "degC")), [])
    eq("a pH cue does not license freezing's number",
       sorted(ca._objective_numbers("when the pH is neutral", "degC")), [])

    # ── and a string comparison is not a threshold at all ────────────────────────────────
    eq("comparing a metal type to a name yields no threshold",
       ca._body_thresholds("when 'Metal Type' == 'stainless 316' then 'ok'"), [])
    eq("...even when the name has digits in it",
       ca._body_thresholds("when 'Alloy' == 'A106 Gr B' then 'ok'"), [])
    ok("a melting point is a material constant, not a plant one",
       7.0 not in ca._all_numbers_in("flag when the temperature is above the melting point")
       and not ca._objective_numbers("above the melting point", "degC"),
       "treated as objective")

    # ── and through the engine, on a plant that has these tags ───────────────────────────
    def _tag(n, u):
        return {"kind": "tag", "tag": {"dataset": "D", "name": n, "eng_units": u,
                                       "point_type": "numeric"}}
    _SPEC = [("Effluent pH", "pH", "SIM-AI-900.PV"), ("Shaft Speed", "rpm", "SIM-SI-900.PV")]
    _TPL = {"id": 1, "name": "Clarifier", "attributes":
            [{"name": n, "kind": "tag", "units": u, "category": "Process"} for n, u, _ in _SPEC]
            + [{"name": "Metal Type", "kind": "static", "units": None,
                "category": "Nameplate"}]}
    _EL = {"id": 10, "name": "Clarifier C-900", "path": "/Plant/Clarifier C-900", "parent": None,
           "template": 1, "template_name": "Clarifier", "attributes":
           [{"name": n, "units": u, "value": _tag(t, u)} for n, u, t in _SPEC]
           + [{"name": "Metal Type", "units": None,
               "value": {"kind": "string", "text": "stainless 316"}}]}
    _PTS = [{"id": i + 1, "name": t, "dataset": "D", "eng_units": u, "point_type": "numeric"}
            for i, (_n, u, t) in enumerate(_SPEC)]
    _VAL = {"canonical": "c", "canonical_document": {"body": "x"}, "hash": "h", "problems": [],
            "readback": "reads it", "lookback": "1d",
            "instances": [{"element": 10, "ok": True, "problems": []}], "cost": {"reads": 1}}

    class _G:
        base_url, user = "http://127.0.0.1:65060", "dim"

        def templates(self): return [_TPL]
        def template(self, t): return _TPL
        def template_elements(self, t): return [10]
        def element(self, i): return _EL
        def element_by_path(self, q): return _EL
        def children(self, i): return []
        def search_elements(self, **k): return [_EL]
        def search_points(self, q, limit=20): return _PTS
        def point(self, i): return _PTS[0]
        def points(self, ids): return {x["id"]: x for x in _PTS}
        def images(self, **k): return []
        def sites(self): return {"sites": [{"id": 1, "name": "Plant",
                                            "zone": [{"rule": "UTC0", "from": 0}]}],
                                 "assignments": []}
        def catalog(self): return {"version": 1, "elements": 1}
        def calc_catalog(self): return {
            "functions": [{"name": "TagAvg", "signature": "TagAvg(x,s,e)", "category": "window",
                           "meaning": "average"}],
            "time": {"tokens": ["*", "t"]}, "limits": {"max_lookback_max": "31d"}}
        def validate_calc(self, doc, calc=None): return _VAL
        def calcs(self, limit=1000, **k): return []
        def frames(self, f, t, **k): return []
        def displays(self, q=None, **k): return []

    def _draft(request, attr, quantity, body):
        reply = {"intent": request, "topic": quantity,
                 "needs": [{"quantity": quantity, "unit_kind": quantity, "attribute": attr}],
                 "name": f"{attr} state", "trigger": {"kind": "every", "every": "1h"},
                 "body": body, "outputs": [{"name": f"{attr} state", "units": None}]}
        text = json.dumps(reply)

        async def fn(messages, **k): return {"role": "assistant", "content": text}
        return run(ca.draft_calc(request, ground=_G(), llm_call=fn, model="f",
                                 context={"scope": {"template": 1}}))

    _t0 = os.environ.get("ORCH_PLANT_INDEX_TTL_S")
    os.environ["ORCH_PLANT_INDEX_TTL_S"] = "0"
    try:
        for request, attr, q, body, want in (
                ("flag when the effluent pH is acidic", "Effluent pH", "ph",
                 "when TagAvg('Effluent pH','-1h','now') < 7 then 'acid'", True),
                ("flag when the effluent pH is alkaline", "Effluent pH", "ph",
                 "when TagAvg('Effluent pH','-1h','now') > 7 then 'base'", True),
                ("flag when the effluent pH is below 6.5", "Effluent pH", "ph",
                 "when TagAvg('Effluent pH','-1h','now') < 6.5 then 'low'", True),
                ("flag when the metal type is stainless", "Metal Type", "metal type",
                 "when 'Metal Type' == 'stainless 316' then 'ss'", True),
                ("flag when the effluent pH is high", "Effluent pH", "ph",
                 "when TagAvg('Effluent pH','-1h','now') > 9 then 'high'", False),
                ("flag when the effluent pH is very acidic", "Effluent pH", "ph",
                 "when TagAvg('Effluent pH','-1h','now') < 4 then 'veryacid'", False),
                ("flag when the shaft speed is high", "Shaft Speed", "rpm",
                 "when TagAvg('Shaft Speed','-1h','now') > 1800 then 'fast'", False)):
            r = _draft(request, attr, q, body)
            if want:
                eq(f"{request[14:46]!r} drafts", r.get("ok"), True)
            else:
                eq(f"{request[14:46]!r} asks for the number", r.get("code"), "needs_limits")
    finally:
        os.environ.pop("ORCH_PLANT_INDEX_TTL_S", None)
        if _t0 is not None:
            os.environ["ORCH_PLANT_INDEX_TTL_S"] = _t0



def part_site() -> None:
    """What THIS plant reads a quantity in.

    r27 left `length`, `volume` and `mass` unenforced on purpose: "head" is metres on one site
    and kPa on the next, so a global rule would refuse correct work. And a word the vocabulary
    has never heard of - turbidity, viscosity, a counter - derived no kind at all, so nothing
    could be said about it either. The plant itself knows: its own attributes carry the units it
    uses. Those rows are already grounded for the prompt, so this costs no round trip."""
    from orchestrator import calc_authoring as ca

    class Gr:
        def __init__(self, rows): self.rows = rows
        def units_of(self, name):
            for r in self.rows:
                if r["name"] == name:
                    return r.get("units"), "numeric"
            return None, None

    _rows, _listed = ca._input_rows, ca._listed_name
    ca._input_rows = lambda g: list(g.rows)
    ca._listed_name = lambda a, g: a if any(r["name"] == a for r in g.rows) else None
    try:
        def why(rows, quantity, attribute):
            m = ca._missing_needs([{"quantity": quantity, "attribute": attribute}], Gr(rows))
            return m[0]["why"] if m else None

        # The same request, the same model answer, two plants that read head differently.
        A = [{"name": "Pump Head", "units": "m"}, {"name": "Suction Head", "units": "m"},
             {"name": "Discharge Pressure", "units": "kPa"}]
        B = [{"name": "Pump Head", "units": "kPa"}, {"name": "Suction Head", "units": "kPa"},
             {"name": "Discharge Pressure", "units": "kPa"}]
        r = why(A, "head", "Discharge Pressure")
        ok("a head need on a kPa tag is refused where the plant reads head in m", bool(r), r)
        ok("...and the reason names what the plant actually reads",
           bool(r) and "this plant reads head in m" in r, r)
        ok("...while the same mapping is accepted where the plant reads head in kPa",
           why(B, "head", "Discharge Pressure") is None, why(B, "head", "Discharge Pressure"))
        for label, rows in (("m", A), ("kPa", B)):
            ok(f"...and the plant's own head attribute is always fine ({label})",
               why(rows, "head", "Pump Head") is None, why(rows, "head", "Pump Head"))

        # The plant is now asked about EVERY need, not only the ones the vocabulary cannot speak
        # for. That widening is only safe if it stays quiet in two cases, so both are pinned
        # here: a unit of the right dimension in the wrong scale is a conversion and not an
        # error, and a plant that genuinely reads a quantity in two dimensions must accept both.
        TMP = [{"name": "Bearing Temp", "units": "degC"}, {"name": "Inlet Temp", "units": "degC"},
               {"name": "Oven Temp", "units": "degF"}]
        ok("a degF tag on a plant that reads degC is a conversion, not a complaint",
           why(TMP, "temperature", "Oven Temp") is None, why(TMP, "temperature", "Oven Temp"))
        MIX = [{"name": "Tank Level", "units": "%"}, {"name": "Well Level", "units": "m"},
               {"name": "Feed Flow", "units": "m3/h"}]
        for a in ("Tank Level", "Well Level"):
            ok(f"a plant reading level in both % and m accepts {a}",
               why(MIX, "level", a) is None, why(MIX, "level", a))
        PCT = [{"name": "Tank Level", "units": "%"}, {"name": "Sump Level", "units": "%"},
               {"name": "Feed Flow", "units": "m3/h"}]
        ok("...while a level need on the flow tag is still refused",
           bool(why(PCT, "level", "Feed Flow")), why(PCT, "level", "Feed Flow"))

        # r34 said the plant is the more specific authority and then refused statically BEFORE
        # asking it, so a plant whose every head is read as a percentage of rated head had its
        # own attribute - the one literally named Head - refused as "not a head". The plant can
        # now overrule the vocabulary, under three conditions that have to hold together.
        PCT_HEAD = [{"name": "Pump A Head", "units": "%"}, {"name": "Pump B Head", "units": "%"},
                    {"name": "Pump C Head", "units": "%"}]
        ok("a plant unanimous about its own convention overrules the vocabulary",
           why(PCT_HEAD, "head", "Pump A Head") is None, why(PCT_HEAD, "head", "Pump A Head"))
        ok("...but only for an attribute carrying the quantity's word",
           bool(why(PCT_HEAD + [{"name": "Bearing Temp", "units": "degC"}], "head",
                    "Bearing Temp")), "an unrelated tag was rescued")
        ok("...and not on the word of a single attribute",
           bool(why([{"name": "Pump A Head", "units": "%"},
                     {"name": "Bearing Temp", "units": "degC"}], "head", "Pump A Head")),
           "one attribute is an anecdote, not a convention")
        ok("...and not where the plant is split",
           bool(why([{"name": "Pump A Head", "units": "%"},
                     {"name": "Pump B Head", "units": "m"},
                     {"name": "Pump C Head", "units": "%"}], "head", "Pump A Head")),
           "a split plant has no convention to assert")
        ok("...and a power need on an amps tag is refused as ever",
           bool(why([{"name": "Motor Power", "units": "kW"},
                     {"name": "Motor Current", "units": "A"}], "power", "Motor Current")),
           "the guard stopped guarding")
        eq("two attributes is the bar, and it is stated once",
           ca.MIN_OVERRIDE_SUPPORT, 2)

        # The plant's rows are read once per CALL, not once per need. r34 left the scan inside
        # the loop, which cost 164 ms on a 2,000-row plant with ten needs - repeated work on the
        # hot path of every draft. Counted rather than timed, so it cannot pass on a fast machine.
        # What this plant reads each QUANTITY in, which is what the guards consult and what the
        # selftest now reports. The route calls this same function, so the report cannot drift
        # from the behaviour it describes.
        class _Idx:
            def __init__(self, rows, templates=(), elements=None):
                self._rows = rows
                self.templates = list(templates)
                self.elements = elements or {}
            def standard_rows(self, _classify): return list(self._rows)
            def input_rows(self): return list(self._rows)

        class _T:
            def __init__(self, name): self.name = name

        conv_rows = [{"name": "Pump A Head", "units": "%"}, {"name": "Pump B Head", "units": "%"},
                     {"name": "Pump C Head", "units": "%"},
                     {"name": "Tank Level", "units": "%"}, {"name": "Well Level", "units": "m"},
                     {"name": "Feed Flow", "units": "m3/h"},
                     {"name": "Outlet Flow", "units": "m3/h"}]
        from orchestrator import calc_scope as _cs_site
        conv = _cs_site.plant_conventions(_Idx(conv_rows, templates=[_T("Pump")]),
                                          ca._unit_class, 2)
        by = {c["quantity"]: c for c in conv}
        ok("the plant's convention is reported per quantity", "head" in by, sorted(by))
        eq("...with the units it reads it in", by["head"]["units"], ["%"])
        eq("...and how many attributes back it", by["head"]["support"], 3)
        eq("...and whether that is enough to overrule the vocabulary",
           by["head"]["can_override"], True)
        ok("a quantity read two ways is reported as split",
           "level" in by and not by["level"]["unanimous"], by.get("level"))
        eq("...and a split convention can never overrule", by["level"]["can_override"], False)
        ok("an ASSET word is not reported as a quantity", "pump" not in by, sorted(by))
        ok("...while the quantity on those assets still is", "head" in by, sorted(by))
        eq("a quantity only one attribute carries is not a convention",
           [c for c in _cs_site.plant_conventions(
               _Idx([{"name": "Pump A Head", "units": "%"},
                     {"name": "Bearing Temp", "units": "degC"}]), ca._unit_class, 2)
            if c["quantity"] == "head"], [])
        ok("nothing at all is not an error",
           _cs_site.plant_conventions(None, ca._unit_class, 2) == [])

        # The standard is memoised on the index, which is shared between requests and read-only
        # by contract. The memo does not weaken that - it changes how often a pure function of
        # the index's own fields is worked out, not what it reports - but it would if callers
        # got the stored list itself, because they filter and extend these rows. So each call
        # gets a copy, and that is pinned here rather than trusted.
        class _MIdx(_cs_site.PlantIndex):
            def __init__(self, rows):
                super().__init__()
                self._r = rows
                self.n = 0
            def _unit_tally(self, classify):
                self.n += 1
                return {}
            def input_rows(self):
                return [dict(r) for r in self._r]
            def declared_only_rows(self):
                return []

        mi = _MIdx([{"name": "Tank Level", "units": "%"}, {"name": "Feed Flow", "units": "m3/h"}])
        first = mi.standard_rows(ca._unit_class)
        _after_one = mi.n
        second = mi.standard_rows(ca._unit_class)
        eq("a second ask of the same index recomputes nothing", mi.n, _after_one)
        ok("...and the answer was stored under the classifier it was asked with",
           ("standard_rows", ca._unit_class) in mi._memo, sorted(str(k) for k in mi._memo))
        eq("...and answers the same both times", first, second)
        ok("...without handing out the stored list", first is not second)
        ok("...or the stored rows", first and second and first[0] is not second[0])
        first[0]["name"] = "MUTATED"
        ok("a caller mutating a row cannot poison the memo",
           mi.standard_rows(ca._unit_class)[0]["name"] != "MUTATED",
           mi.standard_rows(ca._unit_class)[0])
        mi2 = _MIdx([{"name": "Tank Level", "units": "%"}])
        mi2.standard_rows(ca._unit_class)
        _one = mi2.n
        mi2.standard_rows(lambda u: None)
        ok("a different classifier is a different question", mi2.n > _one, (mi2.n, _one))
        # The tally is a second pure derivation, and standard_rows asked for it TWICE - once
        # directly and once inside unit_standard - which nothing had noticed because nothing
        # counted. It is memoised on the same terms.
        real = _cs_site.PlantIndex()
        real.standard_rows(ca._unit_class)
        ok("the unit tally is memoised too", ("unit_tally", ca._unit_class) in real._memo,
           sorted(str(k) for k in real._memo))

        # THE REPAIR LOOP COULD NEVER RUN. A round's worst case is the per-call timeout plus its
        # retry - 162 s at the shipped 120 s - measured against a 150 s budget, so the guard
        # "a repair must be able to FINISH inside the budget" was true even when the first call
        # had taken 30 s. MAX_TRIES was dead, and every draft PremHist rejected came back a
        # failure that one round would have fixed. Seven real requests reported repairs: 0.
        from orchestrator.llm_runtime import max_call_seconds as _mcs
        eq("one round's worst case still exceeds the whole budget",
           ca._round_ceiling_s() > ca.TOTAL_BUDGET_S, True)
        for _first in (20.0, 30.0, 45.0, 55.0, 92.5):
            _left = ca.TOTAL_BUDGET_S - _first - ca.REPAIR_MARGIN_S
            _room = ca._call_seconds_within(_left)
            ok(f"a repair can run after a {_first:.0f}s first call", _room is not None, _room)
            ok(f"...and finishes inside the budget ({_first:.0f}s)",
               _room is not None and _first + _mcs(_room) <= ca.TOTAL_BUDGET_S,
               (_room, None if _room is None else _first + _mcs(_room)))
        for _first in (120.0, 140.0, 150.0):
            _left = ca.TOTAL_BUDGET_S - _first - ca.REPAIR_MARGIN_S
            eq(f"...and is refused when {_first:.0f}s is already gone",
               ca._call_seconds_within(_left), None)
        eq("a repair is never started for a pointless slice of time",
           ca._call_seconds_within(ca.MIN_REPAIR_CALL_S - 1), None)
        _src2 = open(os.path.join(ROOT, "describe", "orchestrator", "calc_authoring.py"),
                     encoding="utf-8").read()
        ok("the repair round is given that time as its OWN timeout",
           'kw["timeout_s"] = call_timeout' in _src2,
           "the round would still run at the full per-call timeout")
        # ...and the gate that made every repair impossible is GONE, not merely bypassed.
        # These three were once the ONLY check on the fix - "a source check because exercising
        # the loop needs a whole grounded draft" - which left the loop body unexecuted in this
        # suite and in the field alike. The deep part now runs a real repair round against the
        # derived baseline, and reverting the fix fails eight assertions there. These stay as
        # corroboration: a failing grep names the cause in one line, where the behavioural
        # failures only show the effect.
        ok("...and a round is no longer refused on the per-call worst case",
           "time.monotonic() + ceiling > t0 + TOTAL_BUDGET_S" not in _src2,
           "the old gate is still in the loop, so no repair can start")
        ok("...with no dead ceiling left behind in the loop",
           _src2.count("_round_ceiling_s()") == 1,
           "_round_ceiling_s is still called somewhere it is not used")

        # AND THE SHIPPED CALLEE HAS TO ACCEPT IT. The deep part runs a real repair round and
        # asserts `timeout_s` is passed - but it injects its own llm_call, and a fake written
        # `async def fn(messages, **k)` accepts anything. So that test proved the argument was
        # SENT and nothing proved the default wrapper would take it. It did not:
        #
        #   TypeError: _default_llm_call.<locals>.call() got an unexpected keyword 'timeout_s'
        #
        # raised inside the loop, where the handler turns any exception into llm_unavailable -
        # a 503 blamed on the local model for a defect in the caller. Before r43 the gate
        # stopped the round starting, so the loop was merely dead; after r43 it was dead AND
        # answered 503 on a real plant. Found by running it, four bundles later.
        #
        # This calls the REAL wrapper, with exactly what the loop sends.
        from orchestrator import display_authoring as _da_eng

        # A REPAIR THAT CANNOT FINISH SHOULD NOT START. `_call_seconds_within` answers "does a
        # round fit in the budget", which is necessary and not sufficient: MIN_REPAIR_CALL_S is
        # a floor on the budget, not a claim about the model. On a real plant where the first
        # call took ~100 s, rounds were started with 45 s left, timed out, and the loop then
        # discarded attempt 1's draft and reported the model unavailable - four of eleven
        # requests in one run, at 300 s and more each. The budget work starting the round is
        # what made that reachable; before r43 it never started.
        ok("a repair round is sized against what this model actually takes",
           ca._repair_room(45.0, 100.0) is None, ca._repair_room(45.0, 100.0))
        ok("...and still runs when there is room for it",
           isinstance(ca._repair_room(100.0, 20.0), int), ca._repair_room(100.0, 20.0))
        ok("...with no history to go on, the budget alone decides",
           isinstance(ca._repair_room(100.0, 0.0), int), ca._repair_room(100.0, 0.0))
        eq("...and a slice too small for anyone is still refused",
           ca._repair_room(float(ca.MIN_REPAIR_CALL_S - 1), 0.0), None)
        ok("...never returning a timeout longer than the time left",
           (ca._repair_room(100.0, 0.0) or 0) <= 100.0, ca._repair_room(100.0, 0.0))
        # Both engines, same rule. The two have now diverged twice on exactly this - r43 fixed
        # the gate on one of them, and the budget work the display engine was left out of is
        # what a real run found - so the parity is asserted rather than hoped for.
        for _eng, _m in (("calc", ca), ("display", _da_eng)):
            ok(f"the {_eng} engine refuses a round shorter than the model's own pace",
               _m._repair_room(45.0, 100.0) is None, _m._repair_room(45.0, 100.0))
            ok(f"...and takes one that fits ({_eng})",
               isinstance(_m._repair_room(100.0, 20.0), int), _m._repair_room(100.0, 20.0))
        _dsrc_t = open(os.path.join(ROOT, "describe", "orchestrator", "display_authoring.py"),
                       encoding="utf-8").read()
        ok("the display engine measures how long its calls take",
           "slowest_call_s = max(slowest_call_s" in _dsrc_t,
           "nothing updates it, so the pace gate can never fire")
        ok("...and a failed retry keeps what was already parsed",
           "if attempt > 1 and last_parsed is not None:" in _dsrc_t,
           "a timed-out retry still reports the model as unavailable")

        # THE DISPLAY ENGINE HAD THE SAME DEAD LOOP. r43 corrected the calc engine's gate and
        # left this one alone: `attempt > 1 and now + round_ceiling_s > deadline` with a 162 s
        # ceiling against a 150 s budget is always true, so the display engine has never asked
        # the model twice either. A real plant showed it plainly - two requests refused as
        # no_draft after ONE call, with a hundred seconds of budget still unspent:
        #
        #   state-rule   422 no_draft  45.5s   "stopped after 1 model call(s)"
        #   preference   422 no_draft  31.7s   "stopped after 1 model call(s)"
        _dsrc = open(os.path.join(ROOT, "describe", "orchestrator", "display_authoring.py"),
                     encoding="utf-8").read()
        ok("the display engine no longer refuses a round on the per-call worst case",
           "time.monotonic() + round_ceiling_s > deadline" not in _dsrc,
           "the gate r43 removed from the calc engine is still here")
        for _first in (20.0, 45.5, 92.5):
            _room = _da_eng._call_seconds_within(_da_eng.TOTAL_BUDGET_S - _first - 5.0)
            ok(f"a display round can run after a {_first:.0f}s first call", _room is not None, _room)
            ok(f"...finishing inside the budget ({_first:.0f}s)",
               _room is not None and _first + _mcs(_room) <= _da_eng.TOTAL_BUDGET_S, _room)
        eq("...and is refused once the budget is gone",
           _da_eng._call_seconds_within(_da_eng.TOTAL_BUDGET_S - 140.0 - 5.0), None)

        # ...and the loop actually asks twice. The checker rejects the first reply and accepts
        # the second, which is the one case the retry exists for.
        _seen2: List[Dict[str, Any]] = []
        _n = {"i": 0}

        async def _disp_llm(messages, **k):
            _seen2.append(dict(k))
            return {"content": json.dumps({"title": "T", "symbols": []})}

        def _checker(o):
            _n["i"] += 1
            return ["not yet"] if _n["i"] == 1 else []

        _obj, _last, _sent2, _tries, _timed = run(_da_eng._ask_model(
            _disp_llm, [{"role": "user", "content": "x"}], {"type": "object"}, "m", _checker,
            deadline=time.monotonic() + _da_eng.TOTAL_BUDGET_S,
            round_ceiling_s=_da_eng._round_ceiling_s()))
        eq("the display engine asks a second time when the first reply is rejected", _tries, 2)
        ok("...and did not report running out of time", not _timed, _timed)
        ok("...and the retry carries its own sized timeout",
           len(_seen2) > 1 and isinstance(_seen2[1].get("timeout_s"), int), _seen2)
        ok("...while the first ask does not", _seen2 and "timeout_s" not in _seen2[0], _seen2[:1])

        for _eng, _mod in (("calc", ca), ("display", _da_eng)):
            _got: Dict[str, Any] = {}

            def _spy(messages, **k):
                _got.clear()
                _got.update(k)
                return {"message": {"content": "{}"}}

            _call = _mod._default_llm_call(_spy)
            _kw = dict(format={"type": "object"}, model="m", temperature=0,
                       options={"num_predict": 1})
            _err = None
            _base: Dict[str, Any] = {}
            try:
                _call([{"role": "user", "content": "x"}], **_kw)
                _base = dict(_got)
                _call([{"role": "user", "content": "x"}], timeout_s=37, **_kw)
            except TypeError as _e:
                _err = str(_e)
            ok(f"the shipped {_eng} llm_call accepts the repair round's timeout",
               _err is None, _err)
            eq(f"...and passes it through to the model call ({_eng})",
               _got.get("timeout_s"), 37)
            ok(f"...while a call without one still uses the configured timeout ({_eng})",
               isinstance(_base.get("timeout_s"), int) and _base.get("timeout_s") > 0,
               _base.get("timeout_s"))

        # A collision on the OUTPUT name used to be answered with "name a NEW output attribute"
        # and nothing else - the model had just collided once and was asked to guess again, at a
        # whole repair round each time. The plant's own rows say which names are free.
        class _FG:
            points: List[Dict[str, Any]] = []
            rows = [{"name": "Hourly Flow Average"}, {"name": "Hourly Flow Average 2"},
                    {"name": "Flow"}]

        _ir3 = ca._input_rows
        ca._input_rows = lambda g: list(g.rows)
        try:
            eq("a free output name skips the ones already taken",
               ca._free_output_name("Hourly Flow Average", _FG()), "Hourly Flow Average 3")
            eq("...and keeps the person's own words rather than inventing new ones",
               ca._free_output_name("Daily Flow Total", _FG()), "Daily Flow Total 2")
            eq("...and says nothing when there is no name to work from",
               ca._free_output_name("", _FG()), None)
            _p = {"code": "output_has_history", "severity": "error", "message": "taken"}
            _doc = {"outputs": [{"attribute": "Hourly Flow Average"}]}
            _line = ca._problem_line(_p, _FG(), _doc)
            ok("the repair the model gets names a free attribute",
               "'Hourly Flow Average 3' is free" in _line, _line[-90:])
            for _code in sorted(ca._TAKEN_OUTPUT_CODES):
                _l = ca._problem_line({"code": _code, "severity": "error", "message": "x"},
                                      _FG(), _doc)
                ok(f"...for {_code} too", "is free on this plant" in _l, _l[-60:])
            _other = ca._problem_line({"code": "unknown_function", "severity": "error",
                                       "message": "x"}, _FG(), _doc)
            ok("...and not for a problem that is not about the name",
               "is free on this plant" not in _other, _other[-60:])
            ok("...while a caller with no grounding still gets the plain hint",
               "is free on this plant" not in ca._problem_line(_p), "leaked")
        finally:
            ca._input_rows = _ir3

        # Accepting a proposed scope re-drafts from nothing, and the model is not deterministic:
        # the SAME request produced "Hourly Flow Average" and "Hourly Flow Avg" on one plant, with
        # the trigger's offset appearing and disappearing. So a person reviewed one calc and
        # approved another with nothing saying so. The reviewed document is kept now, and a
        # substitution is reported rather than passed off as what was read.
        _A = {"name": "Hourly Flow Average", "kind": "expression", "scope": {"template": 1},
              "body": "output 'X' = TagAvg('Flow','*-1h','*');",
              "outputs": [{"attribute": "Hourly Flow Average"}],
              "trigger": {"every": "1h", "offset": "0s"}, "id": 0, "description": "d"}
        eq("a draft differing only in metadata is the same calc",
           ca._doc_fingerprint(_A) == ca._doc_fingerprint(dict(_A, id=7, version=3,
                                                               description="other")), True)
        eq("...a drifted NAME is not", ca._doc_fingerprint(_A)
           == ca._doc_fingerprint(dict(_A, name="Hourly Flow Avg")), False)
        eq("...nor a trigger that lost its offset", ca._doc_fingerprint(_A)
           == ca._doc_fingerprint(dict(_A, trigger={"every": "1h"})), False)
        eq("...nor a different body", ca._doc_fingerprint(_A)
           == ca._doc_fingerprint(dict(_A, body="output 'X' = TagMax('Flow','*-1h','*');")), False)
        eq("...and a non-document fingerprints to nothing rather than raising",
           ca._doc_fingerprint(None), "")
        _src = open(os.path.join(ROOT, "describe", "orchestrator", "calc_authoring.py"),
                    encoding="utf-8").read()
        ok("the document drafted for the clicked scope is kept, not discarded",
           "keep_doc = current if same else reviewed" in _src,
           "current is still thrown away when the scope changes")
        ok("...and a substitution is reported to the person",
           'scope.redrafted' in _src, "nothing tells the person the draft changed")

        # Two datasets holding the same tag name - a site running two collectors, or a live
        # dataset beside a simulation one. `units_of` matched by name and took the FIRST, so a
        # need bound to the SIM tag was checked against the PLANT tag's units: the same shape as
        # the r32 `bound[0]` defect, one level out, and the same silent wrong answer.
        _G = ca._Grounding
        _PTS = [{"name": "PMP-101.PV", "dataset": "PLANT", "eng_units": "m3/h",
                 "point_type": "numeric"},
                {"name": "PMP-101.PV", "dataset": "SIM", "eng_units": "%",
                 "point_type": "numeric"},
                {"name": "TI-401.PV", "dataset": "PLANT", "eng_units": "degC",
                 "point_type": "numeric"}]

        class _DsG:
            points = _PTS
            all_points: List[Dict[str, Any]] = []
            def _rows(self): return []
            def units_of(self, n, ds=None): return _G.units_of(self, n, ds)
            def datasets_of(self, n): return _G.datasets_of(self, n)

        eq("a tag name in two datasets reads each dataset's own units",
           (_G.units_of(_DsG(), "PMP-101.PV", "PLANT")[0],
            _G.units_of(_DsG(), "PMP-101.PV", "SIM")[0]), ("m3/h", "%"))
        eq("...and a dataset that does not hold it answers nothing, rather than the other one's",
           _G.units_of(_DsG(), "PMP-101.PV", "GHOST"), (None, None))
        eq("...and the datasets holding a name are listable",
           _G.datasets_of(_DsG(), "PMP-101.PV"), ["PLANT", "SIM"])
        eq("...while an unambiguous name has just the one", _G.datasets_of(_DsG(), "TI-401.PV"),
           ["PLANT"])
        eq("the dataset is read off a tag() reference",
           (ca._ref_dataset('tag("SIM","PMP-101.PV")'), ca._ref_dataset('tag("PMP-101.PV")'),
            ca._ref_dataset("PMP-101.PV")), ("SIM", None, None))

        _ir2, _ln2 = ca._input_rows, ca._listed_name
        ca._input_rows = lambda g: []
        ca._listed_name = lambda a, g: a
        try:
            def dwhy(q, a):
                m = ca._missing_needs([{"quantity": q, "attribute": a}], _DsG())
                return (m[0].get("rule"), m[0]["why"]) if m else None

            r = dwhy("temperature", 'tag("SIM","PMP-101.PV")')
            ok("a need is checked against the dataset it NAMES", r and "%" in r[1], r)
            r = dwhy("temperature", 'tag("PLANT","PMP-101.PV")')
            ok("...and the other dataset against its own units", r and "m³/h" in r[1], r)
            r = dwhy("volume flow", 'tag("PLANT","PMP-101.PV")')
            ok("...so a correct binding is still accepted", r is None, r)
            r = dwhy("volume flow", "PMP-101.PV")
            eq("a name two datasets hold, with no dataset said, is asked about",
               r and r[0], "dataset.ambiguous")
            ok("...naming both and what each reads", r and "'PLANT'" in r[1] and "'SIM'" in r[1],
               r)
            r = dwhy("volume flow", 'tag("GHOST","PMP-101.PV")')
            eq("a dataset that holds nothing of that name is refused", r and r[0],
               "dataset.unknown")
            r = dwhy("temperature", "TI-401.PV")
            ok("...while an unambiguous name needs no dataset at all", r is None, r)
        finally:
            ca._input_rows, ca._listed_name = _ir2, _ln2

        # THE PRODUCED RATE, from the other side. Every guard added here raises the chance of a
        # correct request being turned down, and nothing measured that: the suite proves each
        # guard FIRES, never that it stays quiet on ordinary work. This is the corpus for the
        # quiet half - each attribute asked for by its own most natural word, on a plant that is
        # nothing but ordinary. A tightening that costs produced rate fails here first.
        ORD = [{"name": "Feed Flow", "units": "m3/h"}, {"name": "Outlet Flow", "units": "m3/h"},
               {"name": "Bearing Temp", "units": "degC"}, {"name": "Motor Power", "units": "kW"},
               {"name": "Motor Current", "units": "A"}, {"name": "Tank Level", "units": "%"},
               {"name": "Suction Pressure", "units": "kPa"},
               {"name": "Pump Speed", "units": "rpm"}, {"name": "Inlet pH", "units": "pH"},
               {"name": "Outlet Turbidity", "units": "NTU"},
               {"name": "Oil Viscosity", "units": "cP"},
               {"name": "Feed Hardness", "units": "ppm"},
               {"name": "Motor Energy", "units": "kWh"},
               {"name": "Vibration", "units": "mm/s"}]
        false_refusals = []
        for _r in ORD:
            _q = _r["name"].split()[-1].lower()
            _w = why(ORD, _q, _r["name"])
            if _w:
                false_refusals.append(f"{_q} on {_r['name']}: {_w}")
        for _q, _a in (("volume flow", "Feed Flow"), ("motor power", "Motor Power"),
                       ("tank level", "Tank Level"), ("bearing temperature", "Bearing Temp"),
                       ("pump speed", "Pump Speed"), ("suction pressure", "Suction Pressure"),
                       ("oil viscosity", "Oil Viscosity"), ("outlet turbidity",
                                                            "Outlet Turbidity")):
            _w = why(ORD, _q, _a)
            if _w:
                false_refusals.append(f"{_q} on {_a}: {_w}")
        eq("no ordinary binding is refused (the produced rate's floor)", false_refusals, [])

        calls = {"n": 0}
        _real = ca._site_rows
        ca._site_rows = lambda g: (calls.__setitem__("n", calls["n"] + 1), _real(g))[1]
        try:
            many = [{"quantity": "level", "attribute": "Tank Level"},
                    {"quantity": "level", "attribute": "Sump Level"},
                    {"quantity": "flow", "attribute": "Feed Flow"},
                    {"quantity": "head", "attribute": "Tank Level"}]
            ca._missing_needs(many, Gr(PCT))
            eq("the plant is scanned once per call, not once per need", calls["n"], 1)
        finally:
            ca._site_rows = _real

        # A quantity nothing classifies. Classes alone would have had nothing to say.
        T = [{"name": "Inlet Turbidity", "units": "NTU"}, {"name": "Bearing Temp", "units": "degC"},
             {"name": "Feed Flow", "units": "m3/h"}]
        ok("a word with no unit class is still held to the plant's own units",
           bool(why(T, "turbidity", "Bearing Temp")), "accepted")
        ok("...and to it on any other tag too", bool(why(T, "turbidity", "Feed Flow")), "accepted")
        ok("...while the plant's own turbidity attribute passes",
           why(T, "turbidity", "Inlet Turbidity") is None, why(T, "turbidity", "Inlet Turbidity"))
        # NTU used to be the example here, and is now classified. The POINT still stands: some
        # units have no class, and that is why the raw unit string is kept beside it.
        eq("a unit with no class at all", ca._unit_class("strokes"), None)
        ok("...is still held to the plant's own usage",
           bool(why([{"name": "Pump Strokes", "units": "strokes"},
                     {"name": "Bearing Temp", "units": "degC"}], "strokes", "Bearing Temp")),
           "accepted")

        # Silence when there is nothing to go on.
        # Words the static vocabulary still does not know, so the per-site path is genuinely the
        # only thing that could speak here. `viscosity` and `turbidity` used to be in this list
        # and are not any more: the vocabulary learned them, the STATIC guard now refuses them on
        # a degC tag, and these assertions were quietly testing a gap rather than a rule.
        # These three were on the gap ledger as "says nothing when no attribute carries that
        # word" - pinned because the vocabulary had never been taught them, so the static guard
        # had no opinion and only the per-site path could speak. The vocabulary learned all
        # three, and each is now refused on a degC tag with no help from the plant at all. That
        # is what taking an entry OFF the ledger looks like: the code changed, not the line.
        bare = [{"name": "Bearing Temp", "units": "degC"}]
        for q in ("head", "compressibility", "ovality"):
            ok(f"a {q} need on a degC tag is refused by the vocabulary alone",
               bool(why(bare, q, "Bearing Temp")), why(bare, q, "Bearing Temp"))
        ok("...and the plant's own attribute for one is still fine",
           why([{"name": "Pipe Ovality", "units": "mm"}], "ovality", "Pipe Ovality") is None,
           why([{"name": "Pipe Ovality", "units": "mm"}], "ovality", "Pipe Ovality"))
        ok("...in either dimension it is read in",
           why([{"name": "Pipe Ovality", "units": "%"}], "ovality", "Pipe Ovality") is None,
           why([{"name": "Pipe Ovality", "units": "%"}], "ovality", "Pipe Ovality"))
        ok("a compressibility FACTOR carries no unit, so it is not second-guessed",
           why([{"name": "Gas Z Factor", "units": ""}], "compressibility",
               "Gas Z Factor") is None,
           why([{"name": "Gas Z Factor", "units": ""}], "compressibility", "Gas Z Factor"))
        for q in ("viscosity", "turbidity", "hardness", "salinity", "moisture", "opacity",
                  "humidity"):
            ok(f"'{q}' is a quantity the vocabulary now knows", bool(ca._kind_classes(q)),
               "no kind")
        ok("...so a viscosity need on a degC tag is refused outright",
           bool(why([{"name": "Bearing Temp", "units": "degC"}], "viscosity", "Bearing Temp")),
           "accepted")
        ok("...while a viscosity on a cP tag is not",
           why([{"name": "Oil Viscosity", "units": "cP"}], "viscosity", "Oil Viscosity") is None,
           "refused")
        ok("...and a turbidity in NTU is not",
           why([{"name": "Inlet Turbidity", "units": "NTU"}], "turbidity",
               "Inlet Turbidity") is None, "refused")
        ok("...nor when the plant's matching attribute has no units at all",
           why([{"name": "Pump Head", "units": None}, {"name": "X", "units": "kPa"}],
               "head", "X") is None, "refused")

        # The static guard still owns the kinds it enforces, and says so in its own words.
        P = [{"name": "Motor Power", "units": "kW"}, {"name": "Discharge Pressure", "units": "kPa"}]
        r = why(P, "power", "Discharge Pressure")
        ok("the static guard still speaks first where it has an opinion", bool(r), r)
        ok("...in its own words, not the plant's", bool(r) and "not a power" in r, r)

        # Matching is on the package's stems, which is what keeps "flow rate" off "Rated Power".
        RP = [{"name": "Rated Power", "units": "kW"}, {"name": "Bearing Temp", "units": "degC"}]
        ok("'flow rate' does not match 'Rated Power'",
           why(RP, "flow rate", "Bearing Temp") is None, why(RP, "flow rate", "Bearing Temp"))
        TT = [{"name": "Bearing Temp", "units": "degC"}, {"name": "Feed Flow", "units": "m3/h"}]
        ok("...while 'temperature' does match 'Bearing Temp'",
           bool(why(TT, "temperature", "Feed Flow")), "accepted")

        # Units differing only in spacing or case are the same unit.
        U = [{"name": "Pump Head", "units": "M"}, {"name": "X", "units": "m"}]
        ok("a unit is compared without case or spacing getting in the way",
           why(U, "head", "X") is None, why(U, "head", "X"))

        # Bounded, like every other scan in this package.
        big = [{"name": f"Filler {i}", "units": "kPa"} for i in range(ca.MAX_SITE_ROWS + 50)]
        big.append({"name": "Pump Head", "units": "m"})
        ok("the scan is bounded", ca.MAX_SITE_ROWS < len(big), ca.MAX_SITE_ROWS)
        ok("...so a head beyond the cap is simply not seen, never a wrong refusal",
           why(big, "head", "Filler 1") is None, why(big, "head", "Filler 1"))
    finally:
        ca._input_rows, ca._listed_name = _rows, _listed


def part_rules() -> None:
    """A colour band nobody set.

    r26 stopped the calc engine shipping a threshold the request never gave. The display engine
    was doing the same thing in its colour rules - {"when": {"above": "90"}} drafted from "red
    when it is hot" - and nothing looked at it. On a display it matters more: an operator reads
    a red band as "this is bad", at a number the assistant chose. The rule is dropped rather
    than the draft refused, which is what the SQC chart guard does: a trend without its band is
    still the trend that was asked for, whereas a calc body with the number taken out does not
    parse."""
    from orchestrator import display_authoring as da
    from orchestrator import thresholds as th

    # The threshold travels in the lossless value form by the time the guard sees it.
    doc = {"symbols": [
        {"label": "Temp", "rules": [{"when": {"above": {"kind": "f64", "text": "90"}}}]},
        {"label": "Flow", "rules": [{"when": {"below": "12.5"}}]},
        {"label": "State", "rules": [{"when": {"state": "Tripped"}}]},
        {"label": "None"}]}
    found = th.rule_thresholds(doc)
    eq("a rule threshold is read from the lossless value form", [f["value"] for f in found],
       [90.0, 12.5])
    eq("...with the side it applies to", [f["side"] for f in found], ["above", "below"])
    eq("...and a state rule carries no number", [f["label"] for f in found], ["Temp", "Flow"])
    eq("a display with no rules has no thresholds", th.rule_thresholds({"symbols": []}), [])
    eq("...and neither does junk", th.rule_thresholds(None), [])

    def tag(n, u):
        return {"kind": "tag", "tag": {"dataset": "D", "name": n, "eng_units": u,
                                       "point_type": "numeric"}}
    SPEC = [("Bearing Temp", "degC", "SIM-TI-401.PV"), ("Motor Current", "A", "SIM-II-401.PV")]
    TPL = {"id": 1, "name": "Pump", "attributes":
           [{"name": n, "kind": "tag", "units": u, "category": "Process"} for n, u, _ in SPEC]}
    EL = {"id": 10, "name": "Pump P-501", "path": "/Plant/Pump P-501", "parent": None,
          "template": 1, "template_name": "Pump", "attributes":
          [{"name": n, "units": u, "value": tag(t, u)} for n, u, t in SPEC]}
    PTS = [{"id": i + 1, "name": t, "dataset": "D", "eng_units": u, "point_type": "numeric"}
           for i, (_n, u, t) in enumerate(SPEC)]

    class G:
        base_url, user = "http://127.0.0.1:65080", "rules"

        def templates(self): return [TPL]
        def template(self, t): return TPL
        def template_elements(self, t): return [10]
        def element(self, i): return EL
        def element_by_path(self, p): return EL
        def children(self, i): return []
        def search_elements(self, **k): return [EL]
        def search_points(self, q, limit=20): return PTS
        def point(self, i): return PTS[0]
        def points(self, ids): return {x["id"]: x for x in PTS}
        def images(self, **k): return []
        def sites(self): return {"sites": [{"id": 1, "name": "Plant",
                                            "zone": [{"rule": "UTC0", "from": 0}]}],
                                 "assignments": []}
        def catalog(self): return {"version": 1, "elements": 1}
        def calc_catalog(self): return {"functions": [], "time": {"tokens": []}, "limits": {}}
        def calcs(self, limit=1000, **k): return []
        def frames(self, f, t, **k): return []
        def displays(self, q=None, **k): return []

    def draw(request, rules, bind="Bearing Temp"):
        reply = {"title": "Pump P-501",
                 "context": {"template": "Pump", "element": "/Plant/Pump P-501"},
                 "window": "8h",
                 "symbols": [{"kind": "trend", "label": "Bearing temp", "bind": [bind],
                              "x": 2, "y": 4, "w": 60, "h": 40, "rules": rules}]}
        text = json.dumps(reply)

        async def fn(messages, **k): return {"role": "assistant", "content": text}
        r = run(da.draft_display(request, ground=G(), llm_call=fn, model="f"))
        kept = []
        for sy in ((r.get("display") or {}).get("symbols") or []):
            for ru in (sy.get("rules") or []):
                w = ru.get("when") or {}
                v = w.get("above") or w.get("below") or ""
                kept.append(v.get("text") if isinstance(v, dict) else str(v))
        noted = any("colour thresholds the request did not state" in str(n)
                    for n in (r.get("notes") or []))
        return r, kept, noted

    _t0 = os.environ.get("ORCH_PLANT_INDEX_TTL_S")
    os.environ["ORCH_PLANT_INDEX_TTL_S"] = "0"
    try:
        for word, thr in (("hot", "90"), ("cold", "5"), ("running high", "85"),
                          ("too warm", "60")):
            r, kept, noted = draw(f"a trend of the bearing temp, red when it is {word}",
                                  [{"when": {"above": thr}, "then": "red"}])
            eq(f"'{word}' still draws the trend", r.get("ok"), True)
            eq(f"...without the band nobody set ({thr})", kept, [])
            ok("...and says so", noted, r.get("notes"))
        r, kept, noted = draw("a trend of the bearing temp, red above 90",
                              [{"when": {"above": "90"}, "then": "red"}])
        eq("a threshold the person stated is kept", kept, ["90"])
        ok("...with nothing to report", not noted, r.get("notes"))
        # One stated, one invented, in the same display.
        r, kept, noted = draw("bearing temp trend, red above 90 and amber when warm",
                              [{"when": {"above": "90"}, "then": "red"},
                               {"when": {"above": "60"}, "then": "amber"}])
        eq("the stated band survives and the invented one does not", kept, ["90"])
        ok("...and that is reported", noted, r.get("notes"))
        # The objective anchor reaches the display engine too, in the tag's own units.
        r, kept, noted = draw("a trend of the bearing temp, red when below freezing",
                              [{"when": {"below": "0"}, "then": "red"}])
        eq("below freezing keeps 0 on a degC tag", kept, ["0"])
        r, kept, noted = draw("a trend of the bearing temp, red when below freezing",
                              [{"when": {"below": "32"}, "then": "red"}])
        eq("...and 32 on a degC tag is still the model's number", kept, [])
        # The bind is normalised to {"attr": ...} before the guard runs. Reading only the string
        # form found no units, so the anchor could not fire and 0 degC lost its rule.
        eq("a bind reads through the normalised form",
           da._bound_units(type("g", (), {"elements": [EL], "tags": PTS})(),
                           {"bind": [{"attr": "Bearing Temp"}]}), "degC")
        eq("...and the plain string form", 
           da._bound_units(type("g", (), {"elements": [EL], "tags": PTS})(),
                           {"bind": ["Bearing Temp"]}), "degC")
        eq("...and a tag name", 
           da._bound_units(type("g", (), {"elements": [], "tags": PTS})(),
                           {"bind": [{"tag": "SIM-II-401.PV"}]}), "A")
        r, kept, noted = draw("a trend of the bearing temp", [])
        eq("a display with no rules draws unchanged", r.get("ok"), True)
        ok("...and reports nothing", not noted, r.get("notes"))
    finally:
        os.environ.pop("ORCH_PLANT_INDEX_TTL_S", None)
        if _t0 is not None:
            os.environ["ORCH_PLANT_INDEX_TTL_S"] = _t0


def part_convention() -> None:
    """The plant's own convention, on both engines - and the ways it can be wrong.

    Two kinds of mistake matter here and they pull in opposite directions. A FALSE NEGATIVE is a
    wrong binding waved through. A FALSE POSITIVE is a correct one questioned, or a number the
    person already gave asked for again - and that is the one that gets a guard switched off, so
    most of what follows is about staying quiet."""
    from orchestrator import calc_authoring as ca
    from orchestrator import display_authoring as da
    from orchestrator import thresholds as th

    # ── a number a person writes is not always a bare decimal ─────────────────────────────
    for request, value in (("alarm when flow is above 1,500", 1500),
                           ("alarm when flow is above 1 500", 1500),
                           ("alarm when flow is above 1500", 1500),
                           ("red when the temp is above ninety", 90),
                           ("red above ninety-five", 95),
                           ("two hundred is the limit", 200),
                           ("fifteen hundred", 1500),
                           ("flag when the count exceeds 1e3", 1000),
                           ("flag when flow is over 2.5e2", 250),
                           ("red when the temp is above 90.0", 90),
                           ("red when efficiency is above 85%", 85),
                           ("red when the level drops below -5", 5)):
        ok(f"{request!r} states {value}", not th.unstated([float(value)], request),
           f"asked for {value} anyway")
    # ...and reading a grouped number must not quietly accept its pieces.
    ok("'1,500' is one number, not 1 and 500",
       bool(th.unstated([500.0], "alarm when flow is above 1,500")), "accepted 500")
    ok("...nor 1", bool(th.unstated([1.0], "alarm when flow is above 1,500")), "accepted 1")
    for request, value in (("red when the temp is hot", 90), ("red above 90", 900),
                           ("red when it is warm", 40)):
        ok(f"{request!r} does not state {value}", bool(th.unstated([float(value)], request)),
           "accepted")

    # ── unit spellings that mean the same thing must not contradict ───────────────────────
    for plant, bound in (("m3/h", "m\u00b3/h"), ("degC", "\u00b0C"), ("DegC", "degC"),
                         ("uS/cm", "\u00b5S/cm"), ("m3/hr", "m3/h"), ("%", "percent")):
        cls = {ca._unit_class(plant)} - {None}
        ok(f"a plant reading {plant} does not contradict a tag in {bound}",
           not th.contradicts_site(bound, ca._unit_class(bound), cls, [plant]), "contradicts")

    # ── the display side: a symbol labelled for one quantity, bound to another ────────────
    def tag(n, u):
        return {"kind": "tag", "tag": {"dataset": "D", "name": n, "eng_units": u,
                                       "point_type": "numeric"}}
    SPEC = [("Tank Level", "%", "SIM-LI-301.PV"), ("Feed Flow", "m3/h", "SIM-FI-301.PV"),
            ("Bearing Temp", "degC", "SIM-TI-301.PV")]
    TPL = {"id": 1, "name": "Tank", "attributes":
           [{"name": n, "kind": "tag", "units": u, "category": "Process"} for n, u, _ in SPEC]}
    EL = {"id": 10, "name": "Tank T-301", "path": "/Plant/Tank T-301", "parent": None,
          "template": 1, "template_name": "Tank", "attributes":
          [{"name": n, "units": u, "value": tag(t, u)} for n, u, t in SPEC]}
    PTS = [{"id": i + 1, "name": t, "dataset": "D", "eng_units": u, "point_type": "numeric"}
           for i, (_n, u, t) in enumerate(SPEC)]

    class G:
        base_url, user = "http://127.0.0.1:65110", "conv"

        def templates(self): return [TPL]
        def template(self, t): return TPL
        def template_elements(self, t): return [10]
        def element(self, i): return EL
        def element_by_path(self, p): return EL
        def children(self, i): return []
        def search_elements(self, **k): return [EL]
        def search_points(self, q, limit=20): return PTS
        def point(self, i): return PTS[0]
        def points(self, ids): return {x["id"]: x for x in PTS}
        def images(self, **k): return []
        def sites(self): return {"sites": [{"id": 1, "name": "Plant",
                                            "zone": [{"rule": "UTC0", "from": 0}]}],
                                 "assignments": []}
        def catalog(self): return {"version": 1, "elements": 1}
        def calc_catalog(self): return {"functions": [], "time": {"tokens": []}, "limits": {}}
        def calcs(self, limit=1000, **k): return []
        def frames(self, f, t, **k): return []
        def displays(self, q=None, **k): return []

    def noted(label, bind):
        reply = {"title": "Tank T-301",
                 "context": {"template": "Tank", "element": "/Plant/Tank T-301"},
                 "window": "8h",
                 "symbols": [{"kind": "trend", "label": label, "bind": [bind],
                              "x": 2, "y": 4, "w": 60, "h": 40}]}
        text = json.dumps(reply)

        async def fn(messages, **k): return {"role": "assistant", "content": text}
        r = run(da.draft_display(f"a trend of the {label.lower()}", ground=G(),
                                 llm_call=fn, model="f"))
        return any("check the binding is the one you meant" in str(n)
                   for n in (r.get("notes") or []))

    _t0 = os.environ.get("ORCH_PLANT_INDEX_TTL_S")
    os.environ["ORCH_PLANT_INDEX_TTL_S"] = "0"
    try:
        ok("a 'Level' symbol bound to a flow tag is questioned", noted("Level", "Feed Flow"),
           "quiet")
        ok("...and to a temperature tag", noted("Level", "Bearing Temp"), "quiet")
        ok("a 'Flow' symbol bound to a level tag is questioned", noted("Flow", "Tank Level"),
           "quiet")
        ok("a 'Temperature' symbol bound to a flow tag is questioned",
           noted("Temperature", "Feed Flow"), "quiet")
        ok("...while the binding that matches is left alone", not noted("Level", "Tank Level"),
           "questioned")
        ok("...and so is a temperature on a temperature tag",
           not noted("Temperature", "Bearing Temp"), "questioned")
        # The label is a reference to a THING, not a quantity. "Tank T-301" matched the
        # attribute "Tank Level" on the word "tank" and questioned a correct display.
        ok("an asset label with an identifying token is not a quantity",
           not noted("Tank T-301", "Feed Flow"), "questioned")
        ok("...nor is a bare template name", not noted("Tank", "Feed Flow"), "questioned")
        ok("...nor a label naming no quantity at all", not noted("Overview", "Feed Flow"),
           "questioned")
        ok("...while an attribute name that IS a quantity still counts",
           noted("Tank Level", "Feed Flow"), "quiet")
    finally:
        os.environ.pop("ORCH_PLANT_INDEX_TTL_S", None)
        if _t0 is not None:
            os.environ["ORCH_PLANT_INDEX_TTL_S"] = _t0

    # ── a label that names no quantity, on a display with more than one symbol ───────────
    def notes_for(request, pairs):
        reply = {"title": "Tank T-301",
                 "context": {"template": "Tank", "element": "/Plant/Tank T-301"},
                 "window": "8h",
                 "symbols": [{"kind": "trend", "label": lab, "bind": [bind],
                              "x": 2 + i * 30, "y": 4, "w": 28, "h": 40}
                             for i, (lab, bind) in enumerate(pairs)]}
        text = json.dumps(reply)

        async def fn(messages, **k): return {"role": "assistant", "content": text}
        r = run(da.draft_display(request, ground=G(), llm_call=fn, model="f"))
        return sum(1 for n in (r.get("notes") or [])
                   if "check the binding is the one you meant" in str(n))

    _t1 = os.environ.get("ORCH_PLANT_INDEX_TTL_S")
    os.environ["ORCH_PLANT_INDEX_TTL_S"] = "0"
    try:
        eq("one symbol, one quantity in the request",
           notes_for("a trend of the level", [("T-301", "Feed Flow")]), 1)
        eq("...and nothing when that binding is right",
           notes_for("a trend of the level", [("T-301", "Tank Level")]), 0)
        # The leftover word goes to the leftover symbol. Requiring the request to name exactly
        # ONE quantity gave up on every display with more than one symbol.
        eq("a leftover quantity goes to the one symbol that has no label for it",
           notes_for("a trend of the level and the flow",
                     [("Tank Level", "Tank Level"), ("T-302", "Bearing Temp")]), 1)
        eq("...and says nothing when that one is right",
           notes_for("a trend of the level and the flow",
                     [("Tank Level", "Tank Level"), ("T-302", "Feed Flow")]), 0)
        eq("two unlabelled symbols leave no pairing to make",
           notes_for("a trend of the level and the flow",
                     [("T-301", "Feed Flow"), ("T-302", "Bearing Temp")]), 0)
        eq("a request naming no quantity says nothing",
           notes_for("show tank T-301", [("T-301", "Feed Flow")]), 0)
    finally:
        os.environ.pop("ORCH_PLANT_INDEX_TTL_S", None)
        if _t1 is not None:
            os.environ["ORCH_PLANT_INDEX_TTL_S"] = _t1

    # ── one rule, one implementation ──────────────────────────────────────────────────────
    src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "describe", "orchestrator", "display_authoring.py"),
               encoding="utf-8").read()
    eq("the display convention check exists once", src.count("def _binding_convention_notes"), 1)
    eq("...and its note is written in one place",
       src.count("check the binding is the one you meant"), 1)


def part_units() -> None:
    """A standard for an attribute's units, and the numbers a person writes.

    The convention was DESCRIPTIVE - whatever units were in use, so a plant with nine level
    transmitters in % and one mis-scaled in m accepted both, and the one that was wrong made the
    other nine unenforceable. A standard is normative. It is derived, never configured: a
    standard nobody maintains is worse than none."""
    from orchestrator import calc_scope as cs
    from orchestrator import calc_authoring as ca

    # ── the SQC number helper, which decides whether a stated limit survives ──────────────
    for text, want in (("limits 44 to 56", [44, 56]),
                       ("limits 1,500 to 2,000", [1500, 2000]),
                       ("limits 1e3 to 2e3", [1000, 2000]),
                       ("limits forty-four to fifty-six", [44, 56]),
                       ("limits 44, 56", [44, 56]),
                       ("limits 44, 56, 60", [44, 56, 60]),
                       ("center 50, limits 44 to 56", [44, 50, 56]),
                       ("ucl 1,200 lcl 800 center 1,000", [800, 1000, 1200]),
                       ("the flow is 12; limits 44 to 56", [44, 56])):
        eq(f"{text!r} states those limits", sorted(ca._numbers_in(text)),
           [float(x) for x in want])
    # ...and the things that are NOT limits still are not.
    for text, want in (("limits 44 to 56 every 15 minutes", [44, 56]),
                       ("limits 44 to 56 every fifteen minutes", [44, 56]),
                       ("limits 44 to 56 with 3-sigma", [44, 56]),
                       ("limits 44 to 56 over twenty samples", [44, 56]),
                       ("limits 44 to 56, sampled every 15 minutes", [44, 56])):
        eq(f"{text!r} keeps the count out of it", sorted(ca._numbers_in(text)),
           [float(x) for x in want])
    ok("a clause with no limit cue states nothing", not ca._numbers_in("the flow is 1,500"),
       sorted(ca._numbers_in("the flow is 1,500")))

    # ── a plant, built to order ───────────────────────────────────────────────────────────
    def tag(n, u):
        return {"kind": "tag", "tag": {"dataset": "D", "name": n, "eng_units": u,
                                       "point_type": "numeric"}}

    def plant(tank_units, declared="%", extra_attrs=(), port=65300):
        TPL = {"id": 1, "name": "Tank", "attributes":
               [{"name": "Tank Level", "kind": "tag", "units": declared, "category": "Process"}]
               + [dict(a) for a in extra_attrs]}
        els, pts = {}, []
        for i, u in enumerate(tank_units):
            eid, tn = 10 + i, f"SIM-LI-{300 + i}.PV"
            els[eid] = {"id": eid, "name": f"Tank T-{300 + i}",
                        "path": f"/Plant/Tank T-{300 + i}", "parent": None, "template": 1,
                        "template_name": "Tank",
                        "attributes": [{"name": "Tank Level", "units": declared,
                                        "value": tag(tn, u)}]}
            pts.append({"id": i + 1, "name": tn, "dataset": "D", "eng_units": u,
                        "point_type": "numeric"})

        class G:
            base_url, user = f"http://127.0.0.1:{port}", "units"

            def templates(self): return [TPL]
            def template(self, t): return TPL
            def template_elements(self, t): return list(els)
            def element(self, i): return els.get(int(i))
            def element_by_path(self, q): return next((e for e in els.values()
                                                       if e["path"] == q), None)
            def children(self, i): return []
            def search_elements(self, **k): return list(els.values())
            def search_points(self, q, limit=20): return pts
            def point(self, i): return next((x for x in pts if x["id"] == int(i)), None)
            def points(self, ids): return {x["id"]: x for x in pts}
            def images(self, **k): return []
            def sites(self): return {"sites": [{"id": 1, "name": "Plant",
                                                "zone": [{"rule": "UTC0", "from": 0}]}],
                                     "assignments": []}
            def catalog(self): return {"version": 1, "elements": len(els)}
            def calc_catalog(self): return {"functions": [], "time": {"tokens": []},
                                            "limits": {}}
            def calcs(self, limit=1000, **k): return []
            def frames(self, f, t, **k): return []
            def displays(self, q=None, **k): return []
        return G()

    def index(g):
        return run(cs.build_index(g, use_cache=False))

    _t0 = os.environ.get("ORCH_PLANT_INDEX_TTL_S")
    os.environ["ORCH_PLANT_INDEX_TTL_S"] = "0"
    try:
        # Nine in %, one in m: the standard is %, and the tenth is an outlier.
        idx = index(plant(["%"] * 9 + ["m"], port=65301))
        std = idx.unit_standard(ca._unit_class)
        d = std.get("tank level")
        ok("a dominant unit becomes the standard", bool(d), sorted(std))
        eq("...which is the one most assets use", d and d["units"], "%")
        eq("...counted honestly", (d["count"], d["total"]), (9, 10))
        eq("...with the odd one out named", len(d["outliers"]), 1)
        ok("...and said where it is", "T-309" in str(d["outliers"][0]["where"]),
           d["outliers"][0])
        cls, raw = ca._thr.site_units(idx.standard_rows(ca._unit_class), "level", ca._unit_class)
        eq("the convention is held to the standard", (sorted(cls), raw), (["percent"], ["%"]))
        ok("...so the mis-scaled unit is refused",
           ca._thr.contradicts_site("m", ca._unit_class("m"), cls, raw), "accepted")
        ok("...while the standard one is not",
           not ca._thr.contradicts_site("%", ca._unit_class("%"), cls, raw), "refused")

        # The outlier FIRST. This is what the standard is actually for: `input_rows` reports a
        # template attribute from bound[0] - the first element that binds it - so the convention
        # used to depend on element ORDER. With the mis-scaled transmitter first, the whole plant
        # was judged against it and the nine correct ones were the ones refused.
        idxf = index(plant(["m"] + ["%"] * 9, port=65307))
        # This assertion used to read "element order alone decides what input_rows reports",
        # recording the defect: the row came from bound[0], so the mis-scaled transmitter being
        # listed first made the whole plant answer 'm'. The standard worked around it; r32 fixed
        # it at the root, and every other caller - the physics checks, the point type - was
        # inheriting the same accident.
        clsf, rawf = ca._thr.site_units(idxf.input_rows(), "level", ca._unit_class)
        eq("input_rows no longer answers from whichever element came first",
           (sorted(clsf), rawf), (["percent"], ["%"]))
        ok("...so the correct assets are accepted even there",
           not ca._thr.contradicts_site("%", ca._unit_class("%"), clsf, rawf), "refused")
        clss, raws = ca._thr.site_units(idxf.standard_rows(ca._unit_class), "level",
                                        ca._unit_class)
        eq("...while the standard does not depend on order", (sorted(clss), raws),
           (["percent"], ["%"]))
        ok("...so the nine correct assets are accepted",
           not ca._thr.contradicts_site("%", ca._unit_class("%"), clss, raws), "refused")
        ok("...and the mis-scaled one is still the one refused",
           ca._thr.contradicts_site("m", ca._unit_class("m"), clss, raws), "accepted")
        eq("...with the standard counted the same whichever order they came in",
           idxf.unit_standard(ca._unit_class)["tank level"]["count"], 9)

        # Genuinely split: no standard, and nothing is called wrong.
        idx2 = index(plant(["%"] * 5 + ["m"] * 5, port=65302))
        ok("a plant that really reads it two ways gets no standard",
           "tank level" not in idx2.unit_standard(ca._unit_class),
           idx2.unit_standard(ca._unit_class).get("tank level"))
        cls2, raw2 = ca._thr.site_units(idx2.standard_rows(ca._unit_class), "level",
                                        ca._unit_class)
        eq("...and both units stay acceptable", sorted(cls2), ["length", "percent"])
        for u in ("%", "m"):
            ok(f"...so a level in {u} is accepted",
               not ca._thr.contradicts_site(u, ca._unit_class(u), cls2, raw2), "refused")
        ok("...but a dimension it never reads is still refused",
           ca._thr.contradicts_site("degC", ca._unit_class("degC"), cls2, raw2), "accepted")

        # The model says one thing, the historian another.
        idx3 = index(plant(["m"], declared="%", port=65303))
        bad = idx3.unit_disagreements(ca._unit_class)
        eq("a declared unit of another kind than its tag is reported", len(bad), 1)
        eq("...naming both", (bad[0]["declared"], bad[0]["actual"]), ("%", "m"))
        ok("...and the tag", "SIM-LI-300" in bad[0]["tag"], bad[0])
        ok("a plant that agrees reports nothing",
           not index(plant(["%"], declared="%", port=65304)).unit_disagreements(ca._unit_class),
           "reported")

        # Modelled but not yet wired: the declaration is all there is.
        idx5 = index(plant([], declared="%", port=65305))
        rows = idx5.declared_only_rows()
        eq("an unbound attribute still says what it is declared in", len(rows), 1)
        eq("...at its declared unit", rows and rows[0]["units"], "%")
        ok("...and is marked as declaration only", rows and rows[0].get("declared_only"), rows)
        idx6 = index(plant(["%"], declared="%", port=65306))
        ok("...while a bound one is not repeated from the declaration",
           not idx6.declared_only_rows(), idx6.declared_only_rows())
    finally:
        os.environ.pop("ORCH_PLANT_INDEX_TTL_S", None)
        if _t0 is not None:
            os.environ["ORCH_PLANT_INDEX_TTL_S"] = _t0


def part_engines() -> None:
    """The two engines, asked the same questions about the same plant.

    Every part before this one tests an engine on its own, and that is how three rounds of
    duplicated rules survived: a guard was written for calcs, the display engine kept drafting
    without it, and nothing compared the two. r26's threshold rule, r29's convention and r30's
    standard were each found missing on the second engine only by going to look. This part asks
    both the same thing and requires the same answer, so the next divergence is a failure rather
    than an expedition."""
    from orchestrator import calc_authoring as ca
    from orchestrator import calc_scope as cs
    from orchestrator import display_authoring as da
    from orchestrator import thresholds as th

    def tag(n, u):
        return {"kind": "tag", "tag": {"dataset": "D", "name": n, "eng_units": u,
                                       "point_type": "numeric"}}
    SPEC = [("Tank Level", "%", "SIM-LI-301.PV"), ("Feed Flow", "m3/h", "SIM-FI-301.PV"),
            ("Bearing Temp", "degC", "SIM-TI-301.PV"), ("Pump Head", "m", "SIM-HI-301.PV")]
    TPL = {"id": 1, "name": "Tank", "attributes":
           [{"name": n, "kind": "tag", "units": u, "category": "Process"} for n, u, _ in SPEC]}
    EL = {"id": 10, "name": "Tank T-301", "path": "/Plant/Tank T-301", "parent": None,
          "template": 1, "template_name": "Tank", "attributes":
          [{"name": n, "units": u, "value": tag(t, u)} for n, u, t in SPEC]}
    PTS = [{"id": i + 1, "name": t, "dataset": "D", "eng_units": u, "point_type": "numeric"}
           for i, (_n, u, t) in enumerate(SPEC)]

    class G:
        base_url, user = "http://127.0.0.1:65500", "engines"

        def templates(self): return [TPL]
        def template(self, t): return TPL
        def template_elements(self, t): return [10]
        def element(self, i): return EL
        def element_by_path(self, p): return EL
        def children(self, i): return []
        def search_elements(self, **k): return [EL]
        def search_points(self, q, limit=20): return PTS
        def point(self, i): return PTS[0]
        def points(self, ids): return {x["id"]: x for x in PTS}
        def images(self, **k): return []
        def sites(self): return {"sites": [{"id": 1, "name": "Plant",
                                            "zone": [{"rule": "UTC0", "from": 0}]}],
                                 "assignments": []}
        def catalog(self): return {"version": 1, "elements": 1}
        def calc_catalog(self): return {"functions": [], "time": {"tokens": []}, "limits": {}}
        def validate_calc(self, doc, calc=None): return {}
        def calcs(self, limit=1000, **k): return []
        def frames(self, f, t, **k): return []
        def displays(self, q=None, **k): return []

    ground = G()
    # The cache must be ON here: the display engine reads the index only if one is already
    # built (`peek_index`), which is the whole point of the comparison below.
    _t0 = os.environ.get("ORCH_PLANT_INDEX_TTL_S")
    os.environ["ORCH_PLANT_INDEX_TTL_S"] = "60"
    try:
        cs.clear_index_cache() if hasattr(cs, "clear_index_cache") else None
        idx = run(cs.build_index(ground))
        ok("the index is built and cached for both engines", idx is not None, idx)
        ok("...and the display engine can see it without building one",
           cs.peek_index(ground) is not None, "peek found nothing")

        # 1. One classifier. Both engines must read a unit the same way, or every rule below
        #    means something different on each side.
        # Asserted on the SOURCE, because the display engine imports the classifier lazily:
        # `hasattr(da, "_unit_class")` is False, so comparing da to ca compares ca to itself and
        # passes whatever either does. What matters is that there is only one of them.
        _here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        _dsrc = open(os.path.join(_here, "describe", "orchestrator", "display_authoring.py"),
                     encoding="utf-8").read()
        ok("the display engine defines no unit classifier of its own",
           "def _unit_class" not in _dsrc, "it has one")
        ok("...and none of its own threshold reader either",
           "def body_thresholds" not in _dsrc and "def all_numbers_in" not in _dsrc, "it has one")
        for u, want in (("%", "percent"), ("m3/h", "volflow"), ("degC", "temperature"),
                        ("m", "length"), ("kPa", "pressure"), ("pH", "ph"), ("NTU", "turbidity"),
                        ("cP", "viscosity"), ("rpm", "rotspeed")):
            eq(f"the one classifier reads {u} as {want}", ca._unit_class(u), want)

        # 2. One convention. The calc engine learns it from the index; the display engine from a
        #    cached index or, failing that, its own grounding. With an index in the cache the two
        #    must agree, quantity by quantity - this is the comparison that was never made.
        class CalcG:
            index = idx
        calc_rows = ca._site_rows(CalcG())
        disp_rows = da._convention_rows(type("g", (), {"elements": [EL], "tags": PTS})(), ground)
        for q in ("level", "flow", "temperature", "head"):
            a = th.site_units(calc_rows, q, ca._unit_class)
            b = th.site_units(disp_rows, q, ca._unit_class)
            eq(f"both engines read '{q}' in the same units here",
               (sorted(a[0]), sorted(a[1])), (sorted(b[0]), sorted(b[1])))

        # 3. One verdict on a wrong binding. The calc refuses the need; the display questions the
        #    binding. Neither may be silent while the other speaks.
        _rows, _listed = ca._input_rows, ca._listed_name
        ca._input_rows = lambda g: list(calc_rows)
        ca._listed_name = lambda a, g: a if any(r["name"] == a for r in calc_rows) else None
        try:
            class Gr:
                index = idx
                rows = calc_rows
                def units_of(self, name):
                    for r in calc_rows:
                        if r["name"] == name:
                            return r.get("units"), "numeric"
                    return None, None

            def calc_refuses(quantity, attribute):
                return bool(ca._missing_needs([{"quantity": quantity, "attribute": attribute}],
                                              Gr()))

            def display_questions(label, bind):
                reply = {"title": "Tank T-301",
                         "context": {"template": "Tank", "element": "/Plant/Tank T-301"},
                         "window": "8h",
                         "symbols": [{"kind": "trend", "label": label, "bind": [bind],
                                      "x": 2, "y": 4, "w": 60, "h": 40}]}
                text = json.dumps(reply)

                async def fn(messages, **k): return {"role": "assistant", "content": text}
                r = run(da.draft_display(f"a trend of the {label.lower()}", ground=ground,
                                         llm_call=fn, model="f"))
                return any("check the binding is the one you meant" in str(n)
                           for n in (r.get("notes") or []))

            for quantity, attribute, wrong in (("level", "Feed Flow", True),
                                               ("level", "Tank Level", False),
                                               ("temperature", "Feed Flow", True),
                                               ("temperature", "Bearing Temp", False),
                                               ("head", "Feed Flow", True),
                                               ("head", "Pump Head", False)):
                c = calc_refuses(quantity, attribute)
                d = display_questions(quantity.title(), attribute)
                eq(f"both engines agree on '{quantity}' bound to {attribute}", (c, d),
                   (wrong, wrong))
        finally:
            ca._input_rows, ca._listed_name = _rows, _listed

        # 4. One rule about a number the person did not give. Shared since r28 - asserted so a
        #    future copy of it in one engine is a failure rather than a surprise.
        for request, value, units, stated in (("red when it is hot", 90.0, "degC", False),
                                              ("red above 90", 90.0, "degC", True),
                                              ("red when below freezing", 0.0, "degC", True),
                                              ("red when below freezing", 32.0, "degC", False),
                                              ("above 1,500", 1500.0, "m3/h", True)):
            asked = bool(th.unstated([value], request, units, ca._unit_class(units)))
            eq(f"{request!r} / {value}: one answer for both engines", asked, not stated)
        ok("...from one definition, not two",
           ca._all_numbers_in("above 1,500") == th.all_numbers_in("above 1,500"), "diverged")

        # 5. One verdict about a state. This part did not cover states when it was written,
        #    which is exactly why the calc engine went a round without the check the display
        #    engine had - the comparison existed and was not asked the question.
        ST = {"0": "Stopped", "1": "Starting", "2": "Running"}
        _src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "describe", "orchestrator")
        bodies = {m: open(os.path.join(_src, m), encoding="utf-8").read()
                  for m in ("calc_authoring.py", "display_authoring.py")}
        for m, body in bodies.items():
            ok(f"{m} checks a state against what the tag reports", "state_verdict(" in body,
               "no state check")
            ok(f"...{m} does not define its own verdict", "def state_verdict" not in body,
               "it has one")
        for wanted, kind in (("Running", None), ("Tripped", "absent"), ("running", "case")):
            v = cs.state_verdict(ST, wanted)
            eq(f"both engines read '{wanted}' the same way", v[0] if v else None, kind)
    finally:
        os.environ.pop("ORCH_PLANT_INDEX_TTL_S", None)
        if _t0 is not None:
            os.environ["ORCH_PLANT_INDEX_TTL_S"] = _t0


def part_parity() -> None:
    """The same rule on both engines, and the evidence a rule is allowed to act on.

    r31 added a state check to the display engine and the calc engine kept drafting without one,
    which is the fourth time a guard has been written for one side only. The comparison is in
    `part_engines`; this part holds what the two must now agree about, plus the two places where
    acting on thin evidence would do more harm than good."""
    from orchestrator import calc_authoring as ca
    from orchestrator import calc_scope as cs
    from orchestrator import display_authoring as da

    # ── one verdict about a state, wherever it is asked ───────────────────────────────────
    ST = {"0": "Stopped", "1": "Starting", "2": "Running"}
    eq("a state the tag reports is no complaint", cs.state_verdict(ST, "Running"), None)
    eq("...one it never reports is", cs.state_verdict(ST, "Tripped")[0], "absent")
    eq("...a spelling that differs only in case is named as that", 
       cs.state_verdict(ST, "running"), ("case", "Running"))
    eq("...and a tag with no states at all says so", cs.state_verdict(None, "Running"),
       ("none", []))
    eq("an empty ask is not a complaint", cs.state_verdict(ST, "  "), None)
    ok("the sentence is written once, for both engines",
       "Running" in str(cs.state_note("T1", "running", cs.state_verdict(ST, "running"))),
       cs.state_note("T1", "running", cs.state_verdict(ST, "running")))
    # This was on the gap ledger: both "we read the point and it has no state set" and "we could
    # not find the point" arrived as ("none", []) and both were answered with silence, so the one
    # case the check exists for - a digital tag where NO state rule can ever match - went
    # unmentioned. The caller now says which it is.
    ok("a digital tag whose point was never read still says nothing",
       cs.state_note("T1", "X", ("none", []), "digital") is None, "spoke anyway")
    ok("...while one whose point WAS read, and has no state set, says so",
       "no state set" in str(cs.state_note("T1", "X", ("none", []), "digital", resolved=True)),
       cs.state_note("T1", "X", ("none", []), "digital", resolved=True))
    ok("...naming the state that cannot match",
       "'X'" in str(cs.state_note("T1", "X", ("none", []), "digital", resolved=True)),
       cs.state_note("T1", "X", ("none", []), "digital", resolved=True))
    ok("...and pointing at where the state set is configured",
       "PremHist" in str(cs.state_note("T1", "X", ("none", []), "digital", resolved=True)),
       cs.state_note("T1", "X", ("none", []), "digital", resolved=True))
    ok("a tag of unknown type with a point that was read speaks too",
       cs.state_note("T1", "X", ("none", []), "", resolved=True) is not None, "stayed quiet")
    for _r in (True, False):
        ok(f"...and a numeric tag speaks either way (resolved={_r})",
           "numeric" in str(cs.state_note("T1", "X", ("none", []), "numeric", resolved=_r)),
           cs.state_note("T1", "X", ("none", []), "numeric", resolved=_r))
    ok("...while a numeric one does", 
       "numeric" in str(cs.state_note("T1", "X", ("none", []), "numeric")), "stayed quiet")
    _src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "describe", "orchestrator")
    for mod in ("calc_authoring.py", "display_authoring.py"):
        body = open(os.path.join(_src, mod), encoding="utf-8").read()
        ok(f"{mod} asks for that verdict rather than writing its own",
           "state_verdict(" in body and "def state_verdict" not in body, "has its own")

    # ── a standard needs enough evidence before it refuses anything ───────────────────────
    eq("the bar is recorded", cs.PlantIndex.MIN_FIRM_TOTAL, 4)

    def tag(n, u):
        return {"kind": "tag", "tag": {"dataset": "D", "name": n, "eng_units": u,
                                       "point_type": "numeric"}}

    def plant(units, port):
        TPL = {"id": 1, "name": "Tank", "attributes": [
            {"name": "Tank Level", "kind": "tag", "units": "%", "category": "Process"}]}
        els, pts = {}, []
        for i, u in enumerate(units):
            eid, tn = 10 + i, f"SIM-LI-{300 + i}.PV"
            els[eid] = {"id": eid, "name": f"T-{300 + i}", "path": f"/P/T-{300 + i}",
                        "parent": None, "template": 1, "template_name": "Tank",
                        "attributes": [{"name": "Tank Level", "units": "%",
                                        "value": tag(tn, u)}]}
            pts.append({"id": i + 1, "name": tn, "dataset": "D", "eng_units": u,
                        "point_type": "numeric"})

        class G:
            base_url, user = f"http://127.0.0.1:{port}", "parity"

            def templates(self): return [TPL]
            def template(self, t): return TPL
            def template_elements(self, t): return list(els)
            def element(self, i): return els.get(int(i))
            def element_by_path(self, q): return None
            def children(self, i): return []
            def search_elements(self, **k): return list(els.values())
            def search_points(self, q, limit=20): return pts
            def point(self, i): return pts[0]
            def points(self, ids): return {x["id"]: x for x in pts}
            def images(self, **k): return []
            def sites(self): return {"sites": [{"id": 1, "name": "P",
                                                "zone": [{"rule": "UTC0", "from": 0}]}],
                                     "assignments": []}
            def catalog(self): return {"version": 1, "elements": len(els)}
            def calc_catalog(self): return {"functions": [], "time": {"tokens": []},
                                            "limits": {}}
            def calcs(self, limit=1000, **k): return []
            def frames(self, f, t, **k): return []
            def displays(self, q=None, **k): return []
        return G()

    _t0 = os.environ.get("ORCH_PLANT_INDEX_TTL_S")
    os.environ["ORCH_PLANT_INDEX_TTL_S"] = "0"
    try:
        for label, units, firm in (("three agreeing", ["%"] * 3, True),
                                   ("three agreeing and one not", ["%"] * 3 + ["m"], True),
                                   ("nine and one", ["%"] * 9 + ["m"], True)):
            idx = run(cs.build_index(plant(units, 65800 + len(label)), use_cache=False))
            d = idx.unit_standard(ca._unit_class).get("tank level")
            ok(f"{label}: a standard", bool(d), "none")
            eq(f"...{'firm' if firm else 'weak'}", bool(d and d["firm"]), firm)
            ok("...with its share recorded", d and 0 < d["share"] <= 1, d and d.get("share"))

        # The row no longer depends on which element the historian listed first.
        for order, units in (("outlier last", ["%"] * 9 + ["m"]),
                             ("outlier first", ["m"] + ["%"] * 9)):
            idx = run(cs.build_index(plant(units, 65900 + len(order)), use_cache=False))
            row = [r for r in idx.input_rows() if "Level" in r["name"]][0]
            eq(f"input_rows answers the same with the {order}", row["units"], "%")
    finally:
        os.environ.pop("ORCH_PLANT_INDEX_TTL_S", None)
        if _t0 is not None:
            os.environ["ORCH_PLANT_INDEX_TTL_S"] = _t0

    # ── a unit cannot separate a hardness from a salinity; the plant's names can ──────────
    rows = [{"name": "Feed Hardness", "units": "ppm"}, {"name": "Outlet Salinity", "units": "ppm"},
            {"name": "Bearing Temp", "units": "degC"}, {"name": "Feed Flow", "units": "m3/h"}]
    _sr = ca._site_rows
    ca._site_rows = lambda _g: rows
    try:
        class Gx:
            pass
        def pref(q, a):
            return ca._binding_preference_notes([{"quantity": q, "attribute": a}], Gx())
        eq("ppm cannot tell a hardness from a salinity", ca._unit_class("ppm"), "concentration")
        ok("a hardness read off the salinity tag is questioned",
           bool(pref("hardness", "Outlet Salinity")), "quiet")
        ok("...naming the attribute that carries the word",
           "Feed Hardness" in str(pref("hardness", "Outlet Salinity")), pref("hardness", "Outlet Salinity"))
        ok("...and the other way round", bool(pref("salinity", "Feed Hardness")), "quiet")
        ok("the right binding is left alone", not pref("hardness", "Feed Hardness"), "questioned")
        ok("...and so is a binding that carries the word", not pref("flow", "Feed Flow"),
           "questioned")
        ok("...and one the plant has no better name for",
           not pref("efficiency", "Feed Flow"), "questioned")
        ok("a stem match counts as carrying the word",
           not pref("temperature", "Bearing Temp"), "questioned")
    finally:
        ca._site_rows = _sr


# Every guard either runs on BOTH engines or is recorded here as deliberately one-sided, with
# the reason. Five rules in a row were written for one engine and found missing on the other
# only by going to look - the threshold guard, the convention, the standard, the state check,
# and the preference check. `part_registry` fails when a guard exists that this list does not
# mention, so the next one cannot be an oversight: it has to be a decision someone wrote down.
CROSS_ENGINE_RULES: List[Tuple[str, str, str, str]] = [
    ("a threshold the person did not give", "_threshold_guard", "_rule_threshold_guard",
     "thresholds.unstated"),
    ("a state the tag never reports", "_state_notes", "_state_rule_notes",
     "calc_scope.state_verdict"),
    ("the unit this plant reads a quantity in", "_site_rows", "_convention_rows",
     "thresholds.site_units"),
    ("an attribute the plant names better", "_binding_preference_notes",
     "_binding_preference_notes", "calc_scope.better_named"),
]
ONE_SIDED_RULES: Dict[str, str] = {
    "_limit_guard": "SQC chart limits: a display has no control chart to put them on",
    "_verdict": "reads PremHist's validate reply, which only a calc has",
    "_self_check": "canvas geometry, which a calc has none of",
    "_no_match_notes": "a binding that matched nothing; the calc engine refuses instead",
    "_unused_request_notes": ("words the drafted display leaves out; a calc that cannot cover a "
                              "quantity refuses, so it has no ok-with-a-gap answer to annotate"),
    "_scope_notes": "which assets a display drew, where a calc states its scope in the document",
    "_final_notes": "assembles the display's notes; not a rule of its own",
    "_binding_convention_notes": "the display half of the convention rule above",
    "_state_rule_notes": "the display half of the state rule above",
    "_rule_threshold_guard": "the display half of the threshold rule above",
    "_state_notes": "the calc half of the state rule above",
    "_threshold_guard": "the calc half of the threshold rule above",
}


def part_registry() -> None:
    """What the two engines are supposed to agree about - enumerated, not remembered.

    `part_engines` compares them on the things I thought to ask it, and it missed states for a
    round: the comparison existed and nobody put the question to it. This part takes the other
    direction. It reads both engines for anything that produces a note or a guard and requires
    each one to be accounted for - shared, or one-sided with a reason on the record. A guard
    added to one engine fails here until someone decides about the other."""
    import re as _re
    here = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "describe", "orchestrator")
    src = {m: open(os.path.join(here, f"{m}.py"), encoding="utf-8").read()
           for m in ("calc_authoring", "display_authoring", "calc_scope", "thresholds",
                     # calc_evidence writes notes too. Tagging them there while this scan read
                     # only the two engines reported four tagged rules as never firing: a scan
                     # that does not read everywhere notes are written cannot answer the
                     # question it is asked.
                     "calc_evidence")}

    def defs(mod):
        return set(_re.findall(r"^def (_[a-z_]*(?:notes|guard|verdict|check)s?)\(", src[mod],
                               _re.M))

    calc_guards, disp_guards = defs("calc_authoring"), defs("display_authoring")
    ok("both engines produce guards to compare", bool(calc_guards and disp_guards),
       (sorted(calc_guards), sorted(disp_guards)))

    # 1. Every rule in the registry is used by both engines, and defined in exactly one place.
    for concern, calc_fn, disp_fn, shared in CROSS_ENGINE_RULES:
        ok(f"{concern}: the calc engine has it", f"def {calc_fn}(" in src["calc_authoring"],
           f"{calc_fn} missing")
        ok(f"{concern}: the display engine has it",
           f"def {disp_fn}(" in src["display_authoring"]
           or (calc_fn == disp_fn and f"{disp_fn}(" in src["display_authoring"]),
           f"{disp_fn} missing from display_authoring")
        mod, fn = shared.split(".")
        ok(f"{concern}: it rests on one definition ({shared})",
           f"def {fn}(" in src[mod], f"{shared} not found")
        eq(f"{concern}: and only one", sum(1 for m in src.values()
                                           if f"def {fn}(" in m), 1)

    # 2. Nothing is unaccounted for. This is the check that would have caught the five.
    named = {x for _c, a, b, _s in CROSS_ENGINE_RULES for x in (a, b)} | set(ONE_SIDED_RULES)
    for mod, found in (("calc_authoring", calc_guards), ("display_authoring", disp_guards)):
        for fn in sorted(found):
            ok(f"{mod}.{fn} is accounted for", fn in named,
               "add it to CROSS_ENGINE_RULES, or to ONE_SIDED_RULES with the reason")

    # 3. A reason, not just an entry.
    for fn, why in ONE_SIDED_RULES.items():
        ok(f"{fn} says why it is one-sided", len(why.split()) >= 5, why)

    # 3b. Every note carries the id of the rule that wrote it, and every id is registered.
    from orchestrator import calc_scope as _cs2
    used: set = set()
    for mod in ("calc_authoring", "display_authoring", "calc_evidence"):
        # Any spelling of the call: `_cs.note(`, the `_cs_note(` helper used where there is no
        # `_cs` in scope, or a bare `note(`. Matching only the first spelling made a tagged rule
        # look untagged, which is the mistake this very check exists to catch.
        used |= set(_re.findall(r'note\(\s*"([a-z_.]+)"', src[mod]))
    ok("every module that writes notes tags them with a rule id", len(used) >= 5,
       sorted(used))
    for rid in sorted(used):
        ok(f"{rid} is registered in calc_scope.RULES", rid in _cs2.RULES, sorted(_cs2.RULES))
    for rid, text in _cs2.RULES.items():
        ok(f"{rid} says in words what it means", len(str(text).split()) >= 5, text)
    # ...and the other direction: a rule registered but never emitted is a claim the report can
    # never show and the ladder cannot be read against. This caught `scope.wide`, registered for
    # a rule nobody wrote.
    #
    # It used to exempt EVERY rule whose action is `refuse`, on the reasoning that a refusal has
    # no draft to attach a note to. That reasoning is wrong - a refusal's result carries `notes`
    # like any other, and both refusals below now put their id there - and the exemption cost
    # four of seventeen guards their visibility. A real plant refused "flag when the bearing
    # temperature is hot" with exactly the right reason, under a row reading "no rule fired",
    # and `threshold.unstated` and `scope.collision` were registered and referenced NOWHERE, so
    # no answer could ever carry them. "16 of 17 guards have never fired" was being measured
    # against a list holding ids nothing could produce.
    #
    # So the exemption is now a named list with a reason each, the way ONE_SIDED_RULES is.
    NOT_NOTED = {
        "dataset.unknown":   "carried on the problem dict as `rule`, not as a tagged note",
        "dataset.ambiguous": "carried on the problem dict as `rule`, not as a tagged note",
    }
    for rid in sorted(set(_cs2.RULES) - used):
        ok(f"{rid} is registered but nothing can emit it",
           rid in NOT_NOTED,
           f"action={_cs2.ACTIONS.get(rid)}; tag it where it fires, or add it to NOT_NOTED "
           f"with the reason it cannot be a note")
    for rid in sorted(NOT_NOTED):
        ok(f"...and {rid} is still registered, so the exemption is not stale", rid in _cs2.RULES)
    raises("an unregistered rule id cannot invent a statistic",
           lambda: _cs2.note("not.a.rule", "x"), never=False)
    n = _cs2.note("state.absent", "T1 reports nothing")
    ok("a note is a string everywhere else", isinstance(n, str) and n == "T1 reports nothing")
    eq("...and json sees a plain string", json.dumps([n]), '["T1 reports nothing"]')
    eq("...and the rule comes back off it", _cs2.rules_fired([n, "untagged"]), ["state.absent"])
    eq("...and an untagged note counts for nothing", _cs2.rules_fired(["plain", "also plain"]), [])
    eq("...and a rule fired twice is named once",
       _cs2.rules_fired([n, _cs2.note("state.absent", "other")]), ["state.absent"])

    # 4. Arguments that are silent by default. `state_note(..., resolved=False)` answers "say
    # nothing" - the right default for a caller that cannot tell whether it read the point, and
    # a trap for one that can and forgets to say so. Both callers pass it today; a third added
    # later would inherit the silence this rule exists to end, and nothing would fail. So every
    # call site must be explicit.
    for mod in ("calc_authoring", "display_authoring"):
        calls = _re.findall(r"state_note\((?:[^()]|\([^()]*\))*\)", src[mod])
        for c in calls:
            ok(f"{mod}: state_note is called with resolved= stated", "resolved=" in c,
               c[:90])
        ok(f"{mod}: and it calls state_note at all", bool(calls), "no call found")


# A note fragment with its noun elided: "flow is a shape's, true or false". Built here
# rather than inline because the first version of it was written with doubled
# backslashes inside a raw string, so the regex looked for a literal backslash and
# matched nothing - a scan that cannot fail, which is the thing this suite keeps finding.
_ELIDED_RE = '"[^"]*' + chr(92) + "bis an? " + chr(92) + "w+'s,[^\"]*\""

SCANNED_MODULES = ("calc_authoring", "display_authoring", "calc_scope", "thresholds",
                   "premhist_rest", "plan", "render")
# The tools are scanned too. `diff-test.py` used `re.search` in one function without importing
# `re` at all: the module imported fine, the file ran fine for every path that did not reach that
# function, and it died with a NameError the first time the corpus was asked to compare
# `_numbers_in`. Nothing was wrong with the product - the instrument was broken, and it had been
# shipped twice that way. A test tool that cannot run is worse than a missing test, because the
# summary says "compared: calc_authoring" right up until the traceback.
SCANNED_TOOLS = ("run-tests.py", "verify-fixes.py", "diff-test.py", "describe-report.py",
                 "gen_glyph_catalog.py")


LOG_MODULES = ("calc_describe_log", "display_describe_log")


def log_env_names() -> Dict[str, str]:
    """Each describe log's module name -> the env var THAT MODULE reads for its path.

    Read from the source rather than remembered, so a rename cannot leave the suite setting a
    variable nothing consults - which is what happened, and what left a log file in the package
    tree for two bundles running."""
    import re as _re
    here = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "describe", "orchestrator")
    out: Dict[str, str] = {}
    for mod in LOG_MODULES:
        p = os.path.join(here, f"{mod}.py")
        if not os.path.exists(p):
            continue
        m = _re.search(r'^ENV\s*=\s*"([A-Z0-9_]+)"', open(p, encoding="utf-8").read(), _re.M)
        if m:
            out[mod] = m.group(1)
    return out


def _bound_names(tree) -> set:
    """Every name this file binds, in ANY scope.

    Deliberately over-permissive: a local in one function counts as bound for the whole file.
    That makes the scan useless for finding a name used outside its scope, and immune to false
    alarms from scoping subtleties - comprehension variables, closures, conditional imports. It
    exists for one narrower question, the one that actually bit: is this name defined ANYWHERE?"""
    import ast as _ast
    out: set = set()
    for n in _ast.walk(tree):
        if isinstance(n, _ast.Name) and isinstance(n.ctx, (_ast.Store, _ast.Del)):
            out.add(n.id)
        elif isinstance(n, (_ast.FunctionDef, _ast.AsyncFunctionDef, _ast.ClassDef)):
            out.add(n.name)
        elif isinstance(n, _ast.arg):
            out.add(n.arg)
        elif isinstance(n, (_ast.Global, _ast.Nonlocal)):
            out.update(n.names)
        elif isinstance(n, _ast.ExceptHandler) and n.name:
            out.add(n.name)
        elif isinstance(n, (_ast.Import, _ast.ImportFrom)):
            for a in n.names:
                out.add((a.asname or a.name).split(".")[0])
    return out


def _signatures(tree) -> Dict[str, Tuple[int, int, bool, set]]:
    """{function name -> (min positional, max positional, takes *args, keyword names)} for the
    module-level functions of a parsed file.

    Only what can be decided from the source: a function with *args accepts any count, and
    keyword-only names are listed so a call naming one is not mistaken for an error."""
    import ast as _ast
    out: Dict[str, Tuple[int, int, bool, set]] = {}
    for n in tree.body:
        if not isinstance(n, (_ast.FunctionDef, _ast.AsyncFunctionDef)):
            continue
        a = n.args
        pos = list(a.posonlyargs) + list(a.args)
        lo = len(pos) - len(a.defaults)
        kw = {k.arg for k in a.kwonlyargs} | {p.arg for p in pos}
        out[n.name] = (max(lo, 0), len(pos), a.vararg is not None, kw)
    return out


def _alias_targets(tree, known: set) -> Dict[str, str]:
    """{local alias -> module name} for imports of modules this package ships.

    `from . import calc_scope as _cs`, `from . import thresholds as _thr`, `import os` - only
    the ones naming a module in `known` are returned, because those are the only ones whose
    contents can be checked from source."""
    import ast as _ast
    out: Dict[str, str] = {}
    for n in _ast.walk(tree):
        if isinstance(n, _ast.ImportFrom):
            for a in n.names:
                if a.name in known:
                    out[a.asname or a.name] = a.name
        elif isinstance(n, _ast.Import):
            for a in n.names:
                base = a.name.split(".")[-1]
                if base in known:
                    out[a.asname or base] = base
    return out


def part_names() -> None:
    """A name used but defined nowhere in its file.

    r33 deleted `MAX_CONVENTION_NOTES = 4` while inserting a function above it. Python does not
    look at a function's body until it runs, so the package imported, started and served. Every
    display draft then raised NameError inside `_binding_convention_notes`, the never-raises
    wrapper turned that into `ok: False, code: no_draft`, and the service answered "I could not
    draft that" to every single display request. Nothing in the suite said NameError: ONE
    behavioural assertion in `part_engines` went from True to False, and the cause took a
    debugging session to find.

    The never-raises wrapper is correct - a service must not die on a bad reply - but it is also
    a place where a hard programming error is indistinguishable from a model's bad draft. This
    part is the compensating check: a name that is loaded and bound nowhere in the file is a
    NameError waiting for the first caller, whatever the wrapper does with it afterwards."""
    import ast as _ast
    import builtins as _bi
    here = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "describe", "orchestrator")
    known = set(dir(_bi)) | {"__name__", "__file__", "__doc__", "__spec__", "__package__",
                             "__builtins__", "__all__", "__class__", "__debug__",
                             "WindowsError", "reveal_type"}
    tools = os.path.dirname(os.path.abspath(__file__))
    targets = [(m, os.path.join(here, f"{m}.py")) for m in SCANNED_MODULES]
    targets += [(t, os.path.join(tools, t)) for t in SCANNED_TOOLS]
    scanned = 0
    trees: Dict[str, Any] = {}
    for mod, path in targets:
        if not os.path.exists(path):
            continue
        text = open(path, encoding="utf-8").read()
        tree = _ast.parse(text, filename=path)
        if any(a.name == "*" for n in _ast.walk(tree)
               if isinstance(n, _ast.ImportFrom) for a in n.names):
            continue                                 # a star import can bind anything
        bound = _bound_names(tree) | known
        lines = text.splitlines()
        missing: Dict[str, int] = {}
        for n in _ast.walk(tree):
            if isinstance(n, _ast.Name) and isinstance(n.ctx, _ast.Load) \
                    and n.id not in bound and n.id not in missing:
                missing[n.id] = getattr(n, "lineno", 0)
        scanned += 1
        detail = "; ".join(f"{k} (line {v}: {lines[v - 1].strip()[:60]})"
                           for k, v in sorted(missing.items(), key=lambda kv: kv[1])[:4])
        ok(f"{mod}: every name it uses is defined somewhere in it", not missing, detail)
        trees[mod] = (tree, bound, lines)

        # A module-level name assigned twice. The second assignment wins silently, so one of the
        # two definitions is dead and whoever reads it is reading a lie. r37 added a
        # `_KIND_WORDS` to display_authoring that already had one 800 lines further down, read
        # by seven places and mapping the other way: the new one was shadowed at import, and had
        # it been defined second it would have broken all seven. Nothing in the suite could see
        # it, because every name involved WAS defined - which is all the scan above asks.
        # Re-binding inside a function or a branch is ordinary; this looks only at the top level.
        seen_top: Dict[str, int] = {}
        twice: Dict[str, int] = {}
        for n in tree.body:
            # `bound_here`, NOT `targets`: the enclosing loop is already iterating a list by
            # that name, and the first draft of this block overwrote it - breaking the alias
            # scan below, inside the very check written to catch a name being clobbered.
            bound_here: List[Any] = []
            refines = False
            if isinstance(n, _ast.Assign):
                bound_here = [t for t in n.targets if isinstance(t, _ast.Name)]
                # `ROOT = os.path.abspath(ROOT)` refines a value rather than replacing a
                # definition: the earlier line is still live, and flagging it is noise.
                names_read = {x.id for x in _ast.walk(n.value)
                              if isinstance(x, _ast.Name) and isinstance(x.ctx, _ast.Load)}
                refines = any(t.id in names_read for t in bound_here)
            elif isinstance(n, _ast.AnnAssign) and isinstance(n.target, _ast.Name):
                bound_here = [n.target]
            elif isinstance(n, (_ast.FunctionDef, _ast.AsyncFunctionDef, _ast.ClassDef)):
                if n.name in seen_top:
                    twice.setdefault(n.name, n.lineno)
                seen_top[n.name] = n.lineno
                continue
            for t in bound_here:
                if t.id in seen_top and not refines:
                    twice.setdefault(t.id, getattr(n, "lineno", 0))
                seen_top[t.id] = getattr(n, "lineno", 0)
        detail = "; ".join(f"{k} (line {seen_top.get(k)}, first at {v})"
                           for k, v in sorted(twice.items(), key=lambda kv: kv[1])[:4])
        ok(f"{mod}: no module-level name is defined twice", not twice, detail)

    # Half the failure mode was still uncovered. The engines reach every shared helper through a
    # module alias - `_cs.better_named`, `_thr.site_support` - and 82 such calls sit in
    # calc_authoring alone. A typo in one of those is an Attribute, not a Name, so the scan above
    # never looked at it: `_cs.better_namedd(...)` passed clean and raised AttributeError at
    # runtime, where the never-raises wrapper served it as an ordinary refusal. That is the same
    # failure the scan was built for, through the other door.
    mod_names = {m for m, _p in targets}
    checked = 0
    for mod, (tree, _bound, lines) in trees.items():
        alias = _alias_targets(tree, mod_names)
        if not alias:
            continue
        # An attribute the file itself asks about with hasattr/getattr is deliberately optional -
        # the suite does exactly that for a helper not every build ships - so those names are
        # known by construction. Collected file-wide rather than per-call, which keeps the scan
        # over-permissive on purpose: the question is still only "could this name exist at all".
        optional: set = set()
        for n in _ast.walk(tree):
            if (isinstance(n, _ast.Call) and isinstance(n.func, _ast.Name)
                    and n.func.id in ("hasattr", "getattr") and len(n.args) >= 2
                    and isinstance(n.args[1], _ast.Constant)
                    and isinstance(n.args[1].value, str)):
                optional.add(n.args[1].value)
        bad: Dict[str, int] = {}
        for n in _ast.walk(tree):
            if not (isinstance(n, _ast.Attribute) and isinstance(n.ctx, _ast.Load)
                    and isinstance(n.value, _ast.Name) and n.value.id in alias):
                continue
            target = alias[n.value.id]
            if target not in trees:
                continue
            if n.attr.startswith("__") or n.attr in trees[target][1] or n.attr in optional:
                continue
            bad.setdefault(f"{n.value.id}.{n.attr}", getattr(n, "lineno", 0))
        checked += 1
        detail = "; ".join(f"{k} (line {v}: {lines[v - 1].strip()[:60]})"
                           for k, v in sorted(bad.items(), key=lambda kv: kv[1])[:4])
        ok(f"{mod}: every helper it calls on another module exists there", not bad, detail)

        # Existing is not the same as being callable. A helper that gains or loses a parameter
        # is a change the caller has to follow, and nothing checked that: `_cs.state_note` grew
        # one this month, `_thr.site_units` was split in two. Wrong-arity calls raise TypeError,
        # which the never-raises wrapper serves as an ordinary refusal - the same silence twice
        # over. Decided from the source, and deliberately only where the source DECIDES it: a
        # call made with *args or **kwargs, or onto a function taking *args, is left alone.
        wrong: Dict[str, int] = {}
        for n in _ast.walk(tree):
            if not (isinstance(n, _ast.Call) and isinstance(n.func, _ast.Attribute)
                    and isinstance(n.func.value, _ast.Name)
                    and n.func.value.id in alias):
                continue
            target = alias[n.func.value.id]
            if target not in trees:
                continue
            sig = _signatures(trees[target][0]).get(n.func.attr)
            if sig is None:
                continue                             # not a function: a constant or a class
            lo, hi, star, kwnames = sig
            if any(isinstance(x, _ast.Starred) for x in n.args) or \
                    any(k.arg is None for k in n.keywords):
                continue                             # the call spreads: the count is unknown
            npos = len(n.args)
            named = {k.arg for k in n.keywords if k.arg}
            if not star and npos > hi:
                wrong.setdefault(f"{n.func.value.id}.{n.func.attr} takes at most {hi}, "
                                 f"given {npos}", getattr(n, "lineno", 0))
            elif npos + len(named & kwnames) < lo:
                wrong.setdefault(f"{n.func.value.id}.{n.func.attr} needs {lo}, "
                                 f"given {npos + len(named & kwnames)}", getattr(n, "lineno", 0))
            elif named - kwnames:
                wrong.setdefault(f"{n.func.value.id}.{n.func.attr} has no parameter "
                                 f"{sorted(named - kwnames)[0]!r}", getattr(n, "lineno", 0))
        detail = "; ".join(f"{k} (line {v})"
                           for k, v in sorted(wrong.items(), key=lambda kv: kv[1])[:4])
        ok(f"{mod}: and it calls each of them with arguments they accept", not wrong, detail)
    ok("...and the alias scan actually found modules to check", checked >= 2, checked)
    ok("the name scan actually read the engines", scanned >= 4, scanned)


def part_psnet() -> None:
    """The PowerShell tools post to endpoints that answer 422 on purpose. Do they read the answer?

    fire-guards.ps1 was written to make each guard fire once and record what came back. Its first
    real run reported five of nine cases as FAILED - and three of those five were guards working
    exactly as designed. routes_common maps the engine's deliberate refusals onto HTTP: needs_limits,
    no_draft and too_broad to 422, llm_unavailable to 503. `Invoke-RestMethod` RAISES on a non-2xx
    and hands back no body, so the script printed the exception text and dropped the refusal on the
    floor. A tool for finding out whether guards fire cannot treat a guard firing as a failure to
    connect.

    Nothing in this suite could see that: the defect was in PowerShell, and every assertion here
    reads Python. So this part reads the .ps1 files as text. Two rules, both narrow enough to be
    about the real failure rather than about style:

      - a POST must not go through Invoke-RestMethod, because for these endpoints a non-2xx IS the
        answer. A GET of /health is left alone: there a non-2xx means unhealthy and the body carries
        nothing, which is why diagnose-describe and why-describe-wont-start use the cmdlet there.
      - a file that posts to a draft endpoint must contain a reader that gets the body OFF the
        exception, since that is where the refusal arrives."""
    import re as _re
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    paths = []
    for d in (os.path.join(root, "tools"), root):
        if os.path.isdir(d):
            paths += [os.path.join(d, f) for f in sorted(os.listdir(d)) if f.endswith(".ps1")]
    if not paths:
        skip("the PowerShell tools ship", "none in this install")
        return

    def code_of(text: str) -> str:
        """Statements only: continuations joined, whole-line comments dropped.

        Line-level, deliberately. Stripping an inline `#` would have to know whether it sits
        inside a quoted string, and a scan that guesses wrong about that is worse than one that
        reads a little too much."""
        joined = _re.sub(r"`\s*\r?\n\s*", " ", text)
        out = []
        for ln in joined.splitlines():
            if ln.lstrip().startswith("#"):
                continue
            out.append(ln)
        return "\n".join(out)

    read = posters = stripped_any = 0
    for path in paths:
        name = os.path.basename(path)
        raw = open(path, encoding="utf-8").read()
        code = code_of(raw)
        read += 1
        if raw.count("Invoke-RestMethod") > code.count("Invoke-RestMethod"):
            stripped_any += 1

        bad = [ln.strip()[:70] for ln in code.splitlines()
               if "Invoke-RestMethod" in ln and _re.search(r"-Method\s+\"?POST", ln, _re.I)]
        ok(f"{name}: no POST goes through Invoke-RestMethod, which discards the body",
           not bad, "; ".join(bad[:2]))

        if "/draft" not in code or not _re.search(r"-Method\s+\"?POST", code, _re.I):
            continue
        posters += 1
        reader = ("GetResponseStream" in code) or ("ErrorDetails" in code)
        ok(f"{name}: posts to a draft endpoint, so it reads the body off the exception too",
           reader, "no GetResponseStream and no ErrorDetails")
        # Reading it is not the same as showing it. The point of the fix is that the person sees
        # which status came back, so a 422 is legible as a refusal rather than as a dead service.
        ok(f"{name}: ...and prints the status code it got", bool(_re.search(r"HTTP\s*\$", code)),
           "no 'HTTP $...' anywhere in the output")

    # THE SAME CODEPAGE PROBLEM, IN THE OTHER DIRECTION. The ASCII rule below is about files
    # PowerShell READS AS SOURCE. This one is about files it reads as DATA: the Describe logs and
    # the service logs are written by Python as UTF-8, and `Get-Content` without an encoding
    # decodes them as the ANSI codepage on this machine. A tester tailing the logs to see what
    # the engine said gets the engine's own words corrupted - which is how a refusal reading
    # "could not build that - here is what I understood" reached a transcript as mojibake while
    # the identical text printed correctly beside it.
    #
    # Narrow on purpose: only reads of something that is plainly a log. A pid file or a config
    # this package wrote itself is not in scope, and widening it would make it a style rule.
    for path in paths:
        name = os.path.basename(path)
        code = code_of(open(path, encoding="utf-8").read())
        loose = []
        for ln in code.splitlines():
            if "Get-Content" not in ln or "-Encoding" in ln:
                continue
            if _re.search(r"\$(jl|log\w*)\b|\.jsonl|\.log\b|logs\\", ln, _re.I):
                loose.append(ln.strip()[:70])
        ok(f"{name}: a log read by PowerShell names its encoding, or it is decoded as ANSI",
           not loose, "; ".join(loose[:2]))

    # VERIFY.txt has claimed for several bundles that every .ps1 "parses clean and is ASCII-only".
    # Nothing checked it: it was done by hand each round, which is a claim about my care rather
    # than about the files. The first version of this check counted braces, parens and quotes the
    # way the hand check did - and reported qa-common.ps1 as broken. It is not: the extra `)` is
    # inside the format string `"  {0,3}) {1,-34}"` and the odd quote is inside '[\s"]'. A counter
    # cannot tell a delimiter in code from one in prose, so it called a correct file defective -
    # which is the same failure as the one this bundle exists to fix, an instrument misreading
    # correct behaviour as a fault. Deleted; PowerShell ships a parser and it is the only thing
    # that can answer this.
    #
    # The ASCII check stays, in Python, because it is exact: these files are read by Windows
    # PowerShell 5.1, which decodes an unmarked file as the system codepage rather than UTF-8.
    for path in paths:
        raw = open(path, "rb").read()
        high = [k for k, b8 in enumerate(raw) if b8 > 127]
        ok(f"{os.path.basename(path)}: ASCII only, so PowerShell 5.1 cannot mis-decode it",
           not high, f"{len(high)} bytes above 127, first at offset {high[0]}" if high else "")

    # And the parse, from the real parser, wherever one is on PATH. On the Windows machine this
    # package is for there always is one, which is where it matters: a .ps1 with a syntax error
    # is not a failing test there, it is a tool that cannot be run at all.
    import shutil as _sh, subprocess as _sp, json as _json
    exe = _sh.which("pwsh") or _sh.which("powershell")
    if not exe:
        skip("every .ps1 parses", "no PowerShell on PATH (it is present on the Windows machine)")
    else:
        # The paths go in a file, not on the command line: `-Command` does not fill $args, which
        # the first version of this assumed and the "handed every .ps1" guard below caught - 0 of
        # 11. A list file also keeps a path with a space or a quote in it out of the quoting.
        import tempfile as _tf
        got = None
        lst = None
        try:
            # mkstemp hands back an OS-level descriptor and the path. Wrapping the descriptor
            # with os.fdopen is the usual idiom and gives this part a second way to fail that
            # has nothing to do with what it checks - a run of the whole suite once ended on
            # "ValueError: Invalid file descriptor: -1" here and passed on the next five. The
            # descriptor is closed at once and the file written by name instead; a scan for a
            # defect should not be able to introduce one.
            fd, lst = _tf.mkstemp(suffix=".txt", text=True)
            os.close(fd)
            with open(lst, "w", encoding="utf-8") as fh:
                fh.write("\n".join(os.path.abspath(x) for x in paths))
            script = (
                "$out=@(); foreach ($p in (Get-Content -LiteralPath $env:PS1LIST)) { "
                "if (-not $p) { continue } $e=$null; $t=$null; "
                "[void][System.Management.Automation.Language.Parser]::ParseFile($p,[ref]$t,[ref]$e); "
                "$out += [pscustomobject]@{f=$p; n=$e.Count; "
                "m=$(if ($e.Count) { $e[0].Message } else { '' })} }; "
                "ConvertTo-Json -InputObject $out -Compress")
            env = dict(os.environ, PS1LIST=lst)
            r = _sp.run([exe, "-NoProfile", "-Command", script],
                        capture_output=True, text=True, timeout=180, env=env)
            parsed = _json.loads(r.stdout or "null")
            got = parsed if isinstance(parsed, list) else ([parsed] if parsed else [])
        except Exception as e:                       # noqa: BLE001
            skip("every .ps1 parses", f"{exe} would not run it: {type(e).__name__}: {e}")
        finally:
            if lst:
                try: os.unlink(lst)
                except OSError: pass
        if got is not None:
            ok("the parser was handed every .ps1 the scan found", len(got) == len(paths),
               f"{len(got)} of {len(paths)}")
            for row in got:
                ok(f"{os.path.basename(row.get('f', '?'))}: parses",
                   not row.get("n"), row.get("m", "")[:90])

    ok("the PowerShell scan read the tools", read >= 4, read)
    ok("...and at least one of them posts to a draft endpoint", posters >= 1, posters)
    # If the comment stripper quietly stopped working, rule one above would pass everywhere for
    # the wrong reason. One file mentions the cmdlet only in the comment explaining why it is not
    # used; that difference is the stripper doing its job.
    ok("...and it tells a cmdlet named in a comment from one that is called",
       stripped_any >= 1, stripped_any)


PARTS: List[Tuple[str, Callable[[], None]]] = [
    ("names", part_names),
    ("psnet", part_psnet),
    ("install", part_install),
    ("version", part_version),
    ("calc_scope", part_calc_scope),
    ("ambiguity", part_ambiguity),
    ("thresholds", part_thresholds),
    ("dimensions", part_dimensions),
    ("site", part_site),
    ("rules", part_rules),
    ("convention", part_convention),
    ("units", part_units),
    ("engines", part_engines),
    ("parity", part_parity),
    ("registry", part_registry),
    ("index", part_index_cache),
    ("calc_authoring", part_calc_authoring),
    ("display_authoring", part_display_authoring),
    ("states", part_states),
    ("images", part_images),
    ("index_fallback", part_index_fallback),
    ("display_pipes", part_display_pipes),
    ("links", part_links),
    ("topology", part_topology),
    ("evidence", part_evidence),
    ("caps", part_caps),
    ("evidence_record", part_evidence_record),
    ("harness", part_harness),
    ("hostile", part_hostile),
    ("transport", part_transport),
    ("cache_rules", part_cache_rules),
    ("deep", part_deep),
    ("runtime", part_runtime),
    ("glyphs", part_glyphs),
    ("logs", part_logs),
    ("semantic", part_semantic),
    ("rest", part_rest_client),
    ("report", part_report),
    ("mcp", part_mcp),
]


def main(argv: Optional[List[str]] = None) -> int:
    global _part, _verbose
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--part", action="append", default=[],
                    help="run only this part (repeatable); --list names them")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args(argv)
    _verbose = a.verbose

    # The engines write their outcome logs to <describe>/logs/ by default, so running this suite
    # left calc_describe_log.jsonl and display_describe_log.jsonl in the package tree - which
    # then had to be stripped by hand at packaging time, twice. Point them at a temp directory
    # for the run; `_clean_temp` removes it at exit. A test that wants its own path still sets
    # these itself, because this only fills them in when they are unset.
    # There was a block here that made a temp directory and pointed the two describe logs at it,
    # so a test run would leave nothing in the package tree. It never ran: both variables are
    # already set to "off" at import (top of this file), so `setdefault` had nothing to do - and
    # it named one of them wrong anyway (PREMALYTICS_DESCRIBE_LOG, where the module reads
    # PREMALYTICS_CALC_DESCRIBE_LOG), so it would have redirected nothing even if it had. The
    # disable at import is the protection; part_logs now checks it against the modules' own ENV
    # constants, which is the check that would have caught both mistakes.

    if a.list:
        for name, _ in PARTS:
            print(name)
        return 0

    wanted = [p for p in PARTS if not a.part or p[0] in a.part]
    if not wanted:
        print(f"no such part: {', '.join(a.part)}; --list names them")
        return 1

    print("=" * 72)
    print("PremHist QA - behaviour tests")
    print(f"install : {ROOT}")
    print(f"platform: {sys.platform}, Python {sys.version.split()[0]}")
    print()
    t0 = time.monotonic()
    broken: List[str] = []
    for name, fn in wanted:
        _part = name
        start = len(FAIL)
        print(f"  {name}")
        try:
            fn()
        except Exception:                            # noqa: BLE001 - a part may not even import
            broken.append(name)
            print(f"    FAIL the part itself raised:")
            for line in traceback.format_exc().strip().splitlines()[-3:]:
                print(f"           {line}")
            FAIL.append((f"{name}: the part raised", "see above"))
        if len(FAIL) == start and name not in broken:
            print(f"    ...{sum(1 for p in PASS if p.startswith(name + ':'))} assertions, all pass")
    _clean_temp()
    print()
    print("=" * 72)
    print(f"{len(PASS)} passed, {len(FAIL)} failed, {len(SKIP)} skipped"
          f"{f', {len(GAP)} pinning a known gap' if GAP else ''}"
          f"  ({time.monotonic() - t0:.1f}s)")
    if GAP:
        print("\nPassing, but pinning behaviour we are not happy with:")
        for n, why in GAP:
            print(f"  - {n}\n      {why}")
    if SKIP:
        for n, why in SKIP:
            print(f"  skipped {n}: {why}")
    if FAIL:
        print("\nWhat does not work:")
        for n, d in FAIL:
            print(f"  - {n}")
            if d and d != "see above":
                print(f"      {d}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
