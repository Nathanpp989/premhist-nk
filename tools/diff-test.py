"""diff-test.py - run the ORIGINAL and the PATCHED code side by side on the same inputs.

    cd %LOCALAPPDATA%\\PremHist-QA
    python-describe\\python.exe tools\\diff-test.py                 against the oldest backup
    python-describe\\python.exe tools\\diff-test.py --list          what it could compare against
    python-describe\\python.exe tools\\diff-test.py --against DIR   a folder you choose
    python-describe\\python.exe tools\\diff-test.py --verbose       print every difference

WHY THIS EXISTS, AND WHY IT IS NOT THE OTHER TWO TOOLS

`verify-fixes.py` answers "did the patch land". `run-tests.py` answers "does each part behave".
Neither can answer the question that matters most after a patch: **did anything change that was
not meant to change**. A test written beside a fix inherits the author's assumptions, so it can
only check what the author already thought of. This checks the one thing no such test can: that
the ~800 behaviours nobody set out to touch still answer exactly as they did before.

It found the worst defect of this whole review. A field cap meant to bound the size of a log
field was quietly re-typing it:

    was  "choices": [{"a": 1}]
    now  "choices": ["{\\"a\\": 1}"]

Every test written for that cap was about SIZE, so none of them could see a type change. Nothing
but running the old code beside the new one would have caught it.

HOW IT FINDS THE ORIGINAL

`apply-patch.ps1` writes a `backup-<timestamp>` folder every time it replaces a file. The OLDEST
one holds the files as they were before any of this was applied - the vendor's own code - so that
is the default reference. Point `--against` at a different backup to compare two bundles instead,
or at any folder holding an `orchestrator` package.

A reference that is missing a module is not an error: the module is simply not compared, and the
report names it. New files (`asset_links.py`, `calc_evidence.py`) have no original by definition.

Read-only, offline, no services, no model call. Exit 0 = no regression, 1 = at least one.
"""
from __future__ import annotations

import argparse
import importlib
import importlib.machinery
import importlib.util
import json
import os
import re
import sys
from typing import Any, Callable, Dict, List, Optional, Tuple

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DESCRIBE = os.path.join(ROOT, "describe")
if os.path.isdir(DESCRIBE) and DESCRIBE not in sys.path:
    sys.path.insert(0, DESCRIBE)

# Nothing here may write a real outcome log.
os.environ["PREMALYTICS_CALC_DESCRIBE_LOG"] = "off"
os.environ["PREMALYTICS_DISPLAY_DESCRIBE_LOG"] = "off"

REF_PKG = "orchestrator_ref"
MODULES = ("calc_scope", "calc_authoring", "display_pipes", "display_glyphs",
           "display_authoring", "calc_describe_log", "llm_runtime", "premhist_rest")


# ── finding something to compare against ──────────────────────────────

def candidates(root: str) -> List[Tuple[str, str]]:
    """`[(label, folder holding the orchestrator modules)]`, oldest first.

    Oldest first on purpose: the first backup apply-patch ever wrote is the closest thing on this
    machine to the vendor's own code, and that is what "did the product change" means."""
    out: List[Tuple[str, str]] = []
    try:
        names = sorted(n for n in os.listdir(root) if n.lower().startswith("backup"))
    except OSError:
        return out
    for n in names:
        d = os.path.join(root, n)
        for sub in (os.path.join(d, "describe", "orchestrator"), os.path.join(d, "orchestrator"), d):
            if os.path.isdir(sub) and any(f.endswith(".py") for f in os.listdir(sub)):
                out.append((n, sub))
                break
    return out


class _RefLoader(importlib.machinery.SourceFileLoader):
    """Loads a reference module with its own package name substituted into its imports.

    These modules do not only import each other relatively; several use the ABSOLUTE package
    name (`from orchestrator import display_pipes`, `from orchestrator.display_glyphs import …`).
    Loaded under another name without rewriting those, the ORIGINAL `display_authoring` would
    import the PATCHED `display_pipes` - and the comparison would quietly be half new code
    against half new code, reporting agreement it had not actually tested.

    `set_data` is a no-op on purpose: the reference is usually the user's `backup-…` folder, and
    a tool that reads it must not write `__pycache__` into it."""

    def get_data(self, path: str) -> bytes:
        data = super().get_data(path)
        if not str(path).endswith(".py"):
            return data
        text = data.decode("utf-8", "replace")
        for old, new in (("from orchestrator import ", f"from {REF_PKG} import "),
                         ("from orchestrator.", f"from {REF_PKG}."),
                         ("import orchestrator.", f"import {REF_PKG}.")):
            text = text.replace(old, new)
        return text.encode("utf-8")

    def set_data(self, *a: Any, **k: Any) -> None:
        return None


class _RefFinder:
    """Finds `orchestrator_ref.<module>` in one folder, and nowhere else."""

    def __init__(self, pkg: str, path: str) -> None:
        self.pkg, self.path = pkg, path

    def find_spec(self, fullname: str, path: Any = None, target: Any = None) -> Any:
        if not fullname.startswith(self.pkg + "."):
            return None
        tail = fullname[len(self.pkg) + 1:]
        if "." in tail:
            return None
        f = os.path.join(self.path, tail + ".py")
        if not os.path.isfile(f):
            return None
        return importlib.util.spec_from_file_location(fullname, f, loader=_RefLoader(fullname, f))


def load_reference(path: str) -> Tuple[Any, List[str], List[str]]:
    """Load `path` as a package beside the installed one → (package, loaded, missing).

    Nothing is copied and nothing on disk is changed; the substitution happens between reading
    the file and compiling it."""
    spec = importlib.machinery.ModuleSpec(REF_PKG, None, is_package=True)
    spec.submodule_search_locations = [path]        # type: ignore[assignment]
    pkg = importlib.util.module_from_spec(spec)
    # Called twice (a test, a caller comparing two references), this would otherwise stack a
    # second finder in front of the first and keep serving the modules already imported from the
    # old folder - a silent wrong answer rather than an error.
    for stale in [f for f in sys.meta_path if getattr(f, "pkg", None) == REF_PKG]:
        sys.meta_path.remove(stale)
    for name in [n for n in list(sys.modules) if n == REF_PKG or n.startswith(REF_PKG + ".")]:
        del sys.modules[name]
    sys.modules[REF_PKG] = pkg
    sys.meta_path.insert(0, _RefFinder(REF_PKG, path))
    loaded: List[str] = []
    missing: List[str] = []
    for m in MODULES:
        if not os.path.isfile(os.path.join(path, m + ".py")):
            missing.append(m)
            continue
        try:
            importlib.import_module(f"{REF_PKG}.{m}")
            loaded.append(m)
        except Exception as e:                       # noqa: BLE001
            missing.append(f"{m} ({type(e).__name__}: {e})")
    return pkg, loaded, missing


# ── comparing ─────────────────────────────────────────────────────────

SAME = 0
# Every comparison's label, so the summary can say how WIDE the corpus is and not only how many
# answers matched. A harness that compares two functions and reports "no regression" for eight
# is the same failure as a fuzz sweep that reports "0 raised" about code it never ran.
_COMPARED: List[str] = []
INTENDED: List[Tuple[str, Any, Any, Any]] = []
PROBLEMS: List[Tuple[str, Any, Any, Any]] = []
SKIPPED: List[str] = []


def cmp(label: str, fn_o: Callable[..., Any], fn_n: Callable[..., Any], args: Tuple[Any, ...],
        intended: Optional[Callable[[Any, Any], bool]] = None) -> None:
    """Run both; record agreement, an intended difference, or a regression.

    An exception is a result like any other: a call that raised in both versions AGREES, and one
    that starts or stops raising is a difference. Comparing only return values would miss that."""
    global SAME
    _COMPARED.append(label)

    def call(fn: Callable[..., Any]) -> Tuple[str, Any]:
        try:
            return ("ok", fn(*args))
        except Exception as e:                       # noqa: BLE001
            return ("raised", type(e).__name__)

    a, b = call(fn_o), call(fn_n)
    if a == b:
        SAME += 1
        return
    (INTENDED if (intended and intended(a, b)) else PROBLEMS).append((label, args, a, b))


# ── the corpus ────────────────────────────────────────────────────────

WORDS = ["status", "statuses", "state", "pump", "pumps", "running", "compressor", "level",
         "temperature", "flow", "vibration", "bearing", "water", "oil", "steam", "shift",
         "analysis", "analyses", "boiler", "boilers", "tank", "valve", "", "  ", "P-501"]

REQUESTS = [
    "the average water level in each tank", "run hours per day for every pump",
    "the bearing temperature of the compressors", "email me the daily total",
    "control chart on Bearing Temp, 3-sigma, every 15 minutes, center 50",
    "center 50, limits 44 to 56", "the oil temperature in each tank",
    "daily maximum of SIM-VIB-101.PV", "Unit 1 Boiler", "Pump P-503",
    "the pump status yesterday", "show me the hydrogen compressor seal flow",
    "", "a" * 500, "the steam flow", "every 8 hours per shift",
    "ucl 3 lcl 15 center 50", "a calc that is 2.5 sigma wide over 30 minutes",
    "average of 12.5 and 7", "the total over the last 24 hours",
    "percentage uptime above 95", "between 10 and 20 degrees",
    # Number forms a person actually writes. Not one of these was in the corpus, so a change to
    # _numbers_in - which IS compared here - produced no difference at all and the harness
    # reported "no regression" about a function whose behaviour had just been rewritten.
    "limits 1,500 to 2,000", "limits 44, 56", "limits 44, 56, 60",
    "limits forty-four to fifty-six", "limits 1e3 to 2e3",
    "limits 44 to 56 every fifteen minutes", "alarm when flow is above 1,500",
    "red when the temp is above ninety", "flag when the count exceeds 1e3",
    "ucl 1,200 lcl 800 center 1,000",
]

PIPES = [
    "connect Pump P-501 to Tank T-301 labeled 'Main steam'",
    "run a steam line from the boiler to the deaerator",
    "connect A to B", "pipe the pump to the tank with a water line",
    "connect P-1 to T-1 labelled \"steam header\"",
    "join the compressor to the cooler", "",
    "connect Pump to Tank labeled 'oil return' with a process line",
    "a gas line from X to Y", "connect the valve to the drain",
]

GLYPH_WORDS = ["pump", "a pump and a valve", "vfd", "control valve", "turbine", "coal feeder",
               "bypass valve", "tank", "a boiler with a stack", "", "breaker", "transformer"]

# The keys the log entry may GAIN. Anything else appearing or disappearing is a regression:
# a reader that does .get() is unaffected by an added field and broken by a removed one.
# `rules` joined it in r36: which guards spoke on this request. Like `evidence` it is None on
# every fixture here, because these notes are plain strings with no rule behind them.
ADDED_LOG_KEYS = {"evidence", "rules"}


def have(pkg: Any, name: str) -> bool:
    return hasattr(pkg, name)


def run_corpus(ref: Any, loaded: List[str]) -> None:
    def ref_mod(name: str) -> Any:
        return sys.modules.get(f"{REF_PKG}.{name}")

    def new_mod(name: str) -> Any:
        return importlib.import_module(f"orchestrator.{name}")

    # 1. calc_scope word handling
    if "calc_scope" in loaded:
        O, N = ref_mod("calc_scope"), new_mod("calc_scope")
        for w in WORDS:
            # The _SYN fix maps both "status" and "statuses" onto "status"; any OTHER change to
            # a stem is a regression, so the predicate names the one word.
            cmp("calc_scope.stem", O.stem, N.stem, (w,),
                intended=lambda a, b: b[1] == "status" and a[1] in ("statu", "statuse"))
            cmp("calc_scope.name_key", O.name_key, N.name_key, (w,))
        for r in REQUESTS:
            cmp("calc_scope.tokens", O.tokens, N.tokens, (r,))
            cmp("calc_scope._distinct_tokens", O._distinct_tokens, N._distinct_tokens, (r,),
                intended=lambda a, b: set(b[1]) <= set(a[1]) and all(not t.isdigit() for t in b[1]))
    else:
        SKIPPED.append("calc_scope word handling")

    # 1b. The vocabulary. Both tables carry a comment promising that every entry was "appended
    # deliberately: first match wins, so these only ever classify a unit that used to come back
    # None" - and nothing enforced it. r33 widened the pressure pattern to take mH2O and ftH2O
    # and taught the word `head`, which is exactly the kind of edit that can silently steal a
    # unit from a class that already had it (`n·m` also spells nanometre, and that one was
    # decided on purpose). So the promise is the predicate: a classification the original made
    # must survive, and the patched version may only fill in what was None before.
    if "calc_authoring" in loaded:
        O, N = ref_mod("calc_authoring"), new_mod("calc_authoring")
        for u in ("m", "ft", "cm", "mm", "kPa", "bar", "psi", "mbar", "atm", "mmHg",
                  "mH2O", "m h2o", "ftH2O", "inH2O", "mmH2O", "inWC", "mmWG", "cmH2O",
                  "%", "degC", "degF", "K", "m3/h", "l/min", "gpm", "kg/h", "t/h",
                  "kW", "MW", "kWh", "A", "V", "Hz", "rpm", "N·m", "nm", "cP", "cSt",
                  "NTU", "ppm", "mg/L", "psu", "pH", "uS/cm", "m/s", "m/s2", "strokes",
                  "1/kPa", "1/Pa", "kPa-1", "psi-1", "1/bar", "bar-1", "1/atm",
                  "", "  ", "widgets", "m³/h"):
            cmp("calc_authoring._unit_class", O._unit_class, N._unit_class, (u,),
                intended=lambda a, b: a == ("ok", None) and b[0] == "ok" and b[1] is not None)
        for w in ("pump head", "head loss", "headloss", "header pressure", "bulkhead",
                  "heading", "discharge head", "tank level", "bearing vibration",
                  "motor power", "feed flow", "viscosity", "turbidity", "hardness",
                  "salinity", "moisture", "opacity", "purity", "solids", "speed",
                  "compressibility", "ovality", "pipe ovality", "gas compressibility",
                  "compressibility factor", "", "  "):
            cmp("calc_authoring._kind_classes", O._kind_classes, N._kind_classes, (w,),
                intended=lambda a, b: a[0] == b[0] == "ok" and set(a[1]) < set(b[1]))

    # 1c. The refusal path itself. `_missing_needs` is where a need is accepted or turned down,
    # and it was not in this corpus at all - 54 functions compared and not the one the product's
    # answers actually come out of. It needs a grounding, so each side is given the same fake
    # plant with its own module's helpers patched, and restored afterwards.
    #
    # The predicate is directional, which is the whole value of comparing it: this round taught
    # the guard to let a plant's unanimous convention overrule the static vocabulary, so the new
    # code may ACCEPT what the old one refused. It may never refuse what the old one accepted -
    # that direction is a regression, and it is the direction a tightening mistake takes.
    if "calc_authoring" in loaded:
        O, N = ref_mod("calc_authoring"), new_mod("calc_authoring")

        class _G:
            def __init__(self, rows): self.rows = rows
            def units_of(self, name):
                for r in self.rows:
                    if r["name"] == name:
                        return r.get("units"), "numeric"
                return None, None

        def _needs_on(mod):
            def run(rows, quantity, attribute):
                ir, ln = mod._input_rows, mod._listed_name
                mod._input_rows = lambda g: list(g.rows)
                mod._listed_name = (lambda a, g:
                                    a if any(r["name"] == a for r in g.rows) else None)
                try:
                    m = mod._missing_needs([{"quantity": quantity, "attribute": attribute}],
                                           _G(rows))
                    return bool(m)                   # refused or not; the wording may differ
                finally:
                    mod._input_rows, mod._listed_name = ir, ln
            return run

        PLANTS = {
            "heads in m": [{"name": "Pump A Head", "units": "m"},
                           {"name": "Pump B Head", "units": "m"},
                           {"name": "Discharge Pressure", "units": "kPa"}],
            "heads in %": [{"name": "Pump A Head", "units": "%"},
                           {"name": "Pump B Head", "units": "%"},
                           {"name": "Bearing Temp", "units": "degC"}],
            "split heads": [{"name": "Pump A Head", "units": "%"},
                            {"name": "Pump B Head", "units": "m"}],
            "levels": [{"name": "Tank Level", "units": "%"},
                       {"name": "Sump Level", "units": "%"},
                       {"name": "Feed Flow", "units": "m3/h"}],
            "power": [{"name": "Motor Power", "units": "kW"},
                      {"name": "Motor Current", "units": "A"}],
            "temps": [{"name": "Bearing Temp", "units": "degC"},
                      {"name": "Oven Temp", "units": "degF"}],
            # The named crossings - a flow read in % (totals in %-h) and a power against an
            # energy. Without a plant that exercises them, dropping _ALLOW_KINDS entirely was a
            # change this corpus did not notice, which it was asked about and failed.
            "flow in %": [{"name": "Feed Flow", "units": "%"},
                          {"name": "Outlet Flow", "units": "%"},
                          {"name": "Bearing Temp", "units": "degC"}],
            "power/energy": [{"name": "Motor Power", "units": "kWh"},
                             {"name": "Motor Energy", "units": "kWh"}],
        }
        for _pname, _rows in PLANTS.items():
            for _q in ("head", "level", "flow", "power", "temperature", "turbidity"):
                for _a in [r["name"] for r in _rows]:
                    cmp("calc_authoring._missing_needs", _needs_on(O), _needs_on(N),
                        (_rows, _q, _a),
                        intended=lambda a, b: a == ("ok", True) and b == ("ok", False))

    # 2. calc_authoring number and reference parsing
    if "calc_authoring" in loaded:
        O, N = ref_mod("calc_authoring"), new_mod("calc_authoring")
        for r in REQUESTS:
            _rich = bool(re.search(r"\d,\d{3}|\d[eE][+-]?\d|\b(?:one|two|three|four|five|six|"
                                   r"seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|"
                                   r"fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|"
                                   r"forty|fourty|fifty|sixty|seventy|eighty|ninety|hundred|"
                                   r"thousand)\b", r, re.I)) or bool(re.search(r",\s*\d", r))
            cmp("calc_authoring._numbers_in", O._numbers_in, N._numbers_in, (r,),
                intended=(lambda a, b: True) if _rich else (lambda a, b: set(b[1]) <= set(a[1])))
        for ref_s in ["c|'Bearing Temp'", "p|'Bearing Temp'", "'Flow'", "Bearing Temp", "x|y|z",
                      "", "c|", "|", "'", "a|'b'|'c'", '"quoted"', "e|\"Run State\""]:
            cmp("calc_authoring._norm_ref", O._norm_ref, N._norm_ref, (ref_s,),
                intended=lambda a, b: isinstance(b[1], str) and "'" not in b[1] and '"' not in b[1])
    else:
        SKIPPED.append("calc_authoring parsing")

    # 3. display_pipes: the request phrases that become a pipe
    if "display_pipes" in loaded:
        O, N = ref_mod("display_pipes"), new_mod("display_pipes")
        for p in PIPES:
            cmp("display_pipes.parse_connects", O.parse_connects, N.parse_connects, (p,),
                intended=lambda a, b: (isinstance(a[1], list) and isinstance(b[1], list)
                                       and len(a[1]) == len(b[1])))
    else:
        SKIPPED.append("display_pipes")

    # 4. display_glyphs: the 90-glyph table and every table derived from it, byte for byte.
    #    No fix in this package was supposed to touch a single one.
    if "display_glyphs" in loaded:
        O, N = ref_mod("display_glyphs"), new_mod("display_glyphs")
        cmp("display_glyphs.GLYPHS", lambda: list(O.GLYPHS), lambda: list(N.GLYPHS), ())
        for k in ("GLYPH_AREA", "GLYPH_CLASS", "GLYPH_WORDS", "GLYPH_CATALOG_NAMES",
                  "EQUIPMENT_SIZES", "EQUIPMENT_FLOORS", "EQUIPMENT_ABS_FLOORS", "SECOND_BINDING",
                  "SYNC_GLYPHS", "VESSEL_GLYPHS", "LETTERS_GLYPHS", "LIMITS_GLYPHS",
                  "RANGE_GLYPHS", "NORMAL_GLYPHS", "ROTATIONS", "AREAS", "CLASS_STATES",
                  "GLYPHS_BY_AREA", "GLYPH_REF_WORDS", "GLYPH_ALIASES", "GLYPH_PHRASES"):
            if have(O, k) and have(N, k):
                cmp(f"display_glyphs.{k}",
                    lambda k=k: json.dumps(getattr(O, k), default=str, sort_keys=True),
                    lambda k=k: json.dumps(getattr(N, k), default=str, sort_keys=True), ())
        for w in GLYPH_WORDS:
            cmp("display_glyphs.request_glyphs", O.request_glyphs, N.request_glyphs, (w,))
        for g in list(O.GLYPHS):
            for fn in ("glyph_of", "letters_of", "glyph_fields", "binding_need", "glyph_states",
                       "glyph_bind_max"):
                if have(O, fn) and have(N, fn):
                    cmp(f"display_glyphs.{fn}", getattr(O, fn), getattr(N, fn), (g,))
    else:
        SKIPPED.append("display_glyphs")

    # 5. plant_refusal over a real index: the medium-words and truncation fixes live here, and
    #    everything else about what this plant can be asked must be unchanged.
    if "calc_scope" in loaded:
        O, N = ref_mod("calc_scope"), new_mod("calc_scope")

        def build(mod: Any, truncated: bool, empty: bool) -> Any:
            t = mod.Template({"id": 1, "name": "Storage Tank",
                              "attributes": [{"name": "Level", "kind": "tag"}]})
            e = mod.Element({"id": 10, "name": "Tank T-301", "path": "/Tank Farm/Tank T-301",
                             "parent": None, "template": 1, "template_name": "Storage Tank",
                             "attributes": [{"name": "Level", "units": "%",
                                             "value": {"kind": "tag",
                                                       "tag": {"dataset": "D",
                                                               "name": "SIM-LI-301.PV",
                                                               "eng_units": "%",
                                                               "point_type": "numeric"}}}]})
            t.elements = [10]
            idx = mod.PlantIndex()
            if not empty:
                idx.templates = [t]
                idx.elements = {10: e}
                idx.points = [{"name": "SIM-LI-301.PV", "description": "tank level"}]
            idx.truncated = truncated
            return idx

        for trunc in (False, True):
            for emp in (False, True):
                io_, in_ = build(O, trunc, emp), build(N, trunc, emp)
                for r in REQUESTS:
                    cmp(f"plant_refusal(truncated={trunc},empty={emp})",
                        lambda rr, i=io_: O.plant_refusal(i, rr),
                        lambda rr, i=in_: N.plant_refusal(i, rr), (r,),
                        intended=lambda a, b, t=trunc: (t and b[1] is None)
                        or (not t and a[1] is not None and b[1] is None))

    # 6. llm_runtime.retry_seconds was EXTRACTED from an inline expression, so there is nothing in
    #    the original to call. It is compared against that expression as the original wrote it.
    N_lr = new_mod("llm_runtime")
    for t in (1, 5, 10, 30, 42, 60, 90, 120, 121, 180, 300, 1000):
        cmp("llm_runtime.retry_seconds (vs the original inline expression)",
            lambda x=t: max(15, int(x * 0.35)), lambda x=t: N_lr.retry_seconds(x), ())

    # 7. the calc outcome log: the outcome vocabulary, and the shape of a line
    if "calc_describe_log" in loaded:
        O, N = ref_mod("calc_describe_log"), new_mod("calc_describe_log")
        for code in ("scope_proposal", "choose_scope", "needs_limits", "no_draft", "too_broad",
                     "bad_request", "llm_unavailable", "weird", None):
            cmp("calc_describe_log.outcome_of",
                lambda c=code: O.outcome_of({"ok": False, "code": c}),
                lambda c=code: N.outcome_of({"ok": False, "code": c}), (),
                intended=lambda a, b: a[1] == "error" and b[1] == "bad_request")
        results = [
            {"ok": True, "document": {"body": "when x then y"}, "intent": "an average",
             "authoring": {"model": "m", "run_id": "r", "repairs": 1}, "notes": ["n"]},
            {"ok": False, "code": "no_draft", "reason": "no data", "missing": ["steam"]},
            {"ok": False, "code": "choose_scope", "choices": [{"a": 1}], "reason": "which?"},
            {"ok": False, "code": "scope_proposal", "scope_proposal": {"why": "w"}},
        ]

        def keys_only_added(a: Any, b: Any) -> bool:
            return set(b[1]) - set(a[1]) <= ADDED_LOG_KEYS and set(a[1]) <= set(b[1])

        def values_only_added(a: Any, b: Any) -> bool:
            try:
                ao, bo = json.loads(a[1]), json.loads(b[1])
            except Exception:                        # noqa: BLE001
                return False
            if set(bo) - set(ao) > ADDED_LOG_KEYS or set(ao) - set(bo):
                return False
            if any(bo.get(k) is not None for k in ADDED_LOG_KEYS):
                return False                         # none of these fixtures carries evidence
            return all(ao[k] == bo[k] for k in ao if k != "ts")

        for res in results:
            cmp("calc_describe_log.entry(keys)",
                lambda r=res: sorted(O.entry("q", None, r, 1.0)),
                lambda r=res: sorted(N.entry("q", None, r, 1.0)), (),
                intended=keys_only_added)
            cmp("calc_describe_log.entry(values)",
                lambda r=res: json.dumps(O.entry("q", None, r, 1.0), default=str, sort_keys=True),
                lambda r=res: json.dumps(N.entry("q", None, r, 1.0), default=str, sort_keys=True),
                (), intended=values_only_added)
    else:
        SKIPPED.append("calc_describe_log")

    # 8. display_authoring pure helpers that must not have moved
    if "display_authoring" in loaded:
        O, N = ref_mod("display_authoring"), new_mod("display_authoring")
        for name in ("_canvas_of", "out_of_scope_only", "nouns_of", "name_key", "_sym_name",
                     "_as_int", "_max_id"):
            if have(O, name) and have(N, name):
                for r in REQUESTS[:12]:
                    cmp(f"display_authoring.{name}", getattr(O, name), getattr(N, name), (r,))
    else:
        SKIPPED.append("display_authoring helpers")

    # 9. the REST client's URL gate: what it will and will not talk to
    if "premhist_rest" in loaded:
        O, N = ref_mod("premhist_rest"), new_mod("premhist_rest")
        for url in ("http://127.0.0.1:4050", "http://localhost:4050", "https://127.0.0.1:4050",
                    "http://10.0.0.5:4050", "http://example.com", "http://[::1]:4050",
                    "http://127.0.0.1:4050/../x", "", "not a url", "file:///etc/passwd",
                    "http://127.0.0.1.evil.com:4050"):
            if have(O, "allowed") and have(N, "allowed"):
                cmp("premhist_rest.allowed", O.allowed, N.allowed, (url,))
    else:
        SKIPPED.append("premhist_rest URL gate")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--against", help="folder holding the reference orchestrator modules")
    ap.add_argument("--root", default=ROOT, help="install root (default: this tool's parent)")
    ap.add_argument("--list", action="store_true", help="show what it could compare against")
    ap.add_argument("--verbose", action="store_true", help="print every difference, not just failures")
    a = ap.parse_args(argv)

    found = candidates(a.root)
    if a.list:
        print(f"Reference copies under {a.root}:")
        for label, path in found:
            print(f"  {label:28s} {path}")
        if not found:
            print("  (none - apply-patch.ps1 writes backup-<timestamp> when it replaces a file)")
        return 0

    path = a.against
    if not path:
        if not found:
            print("No reference copy to compare against.")
            print(f"  Looked for backup-* folders under {a.root}.")
            print("  apply-patch.ps1 writes one every time it replaces a file, so the first")
            print("  patch of a fresh install leaves the vendor's own code there.")
            print("  Use --against DIR to point at a copy yourself.")
            return 0
        # The OLDEST backup is not automatically the most useful reference. One taken before a
        # module existed cannot satisfy the imports of the modules that use it: on a real install
        # the oldest backup left six of eight references unloadable, two modules were compared,
        # and the run still printed "No regression" for all eight. So probe the candidates and
        # take the one that supports the most comparisons, oldest first on a tie.
        best_i, scores = 0, []
        for i, (name, p) in enumerate(found):
            try:
                _pk, ld, _ms = load_reference(os.path.abspath(p))
            except Exception:                        # noqa: BLE001
                ld = []
            scores.append(len(ld))
        if len(found) > 1:
            best_i = max(range(len(found)), key=lambda i: (scores[i], -i))
        path = found[best_i][1]
        why = ("the oldest backup = the code before any patch" if best_i == 0 else
               f"supports {scores[best_i]} references; the oldest backup only "
               f"{scores[0]}, being older than some modules")
        print(f"reference  : {found[best_i][0]}  ({why})")
        if len(found) > 1 and best_i != 0:
            print(f"             (of {len(found)} backups; "
                  + ", ".join(f"{n}={s}" for (n, _p), s in zip(found, scores)) + ")")
    path = os.path.abspath(path)
    if not os.path.isdir(path):
        print(f"Not a folder: {path}")
        return 1

    print("=" * 72)
    print("PremHist QA - differential regression")
    print(f"patched    : {DESCRIBE}")
    print(f"original   : {path}")
    print(f"platform   : {sys.platform}, Python {sys.version.split()[0]}")
    print()
    _pkg, loaded, missing = load_reference(path)
    print(f"  compared  : {', '.join(loaded) if loaded else '(nothing)'}")
    if missing:
        print(f"  no original for: {', '.join(missing)}")
        print("                   (a module added by this package has none by definition)")
    if not loaded:
        print("\nNothing could be loaded from that folder - is it the right one? (--list)")
        return 1
    print()
    run_corpus(_pkg, loaded)

    print("=" * 72)
    by_label: Dict[str, int] = {}
    for _lab in _COMPARED:
        by_label[_lab] = by_label.get(_lab, 0) + 1
    print(f"  identical           : {SAME}")
    print(f"  functions compared  : {len(by_label)} over {len(_COMPARED)} calls")
    print(f"  intended differences: {len(INTENDED)}")
    print(f"  REGRESSIONS         : {len(PROBLEMS)}")
    if SKIPPED:
        print(f"  not compared        : {'; '.join(SKIPPED)}")
    if a.verbose and INTENDED:
        print("\n  Intended differences:")
        for label, args, o, n in INTENDED:
            print(f"    {label}{args!r}\n      was {o[1]!r}\n      now {n[1]!r}")
    if PROBLEMS:
        print("\n  REGRESSIONS - these changed and nothing says they should have:")
        for label, args, o, n in PROBLEMS:
            print(f"    {label}{args!r}\n      was {o[1]!r}\n      now {n[1]!r}")
        print("\n  A regression here means the patched code answers differently on an input")
        print("  no fix was about. Treat it as a bug in the patch until shown otherwise.")
        return 1
    # A verdict may only speak for what was actually compared. This used to print the line below
    # unconditionally, so a run that loaded 2 of 8 references reported "No regression" for all 8.
    total = len(loaded) + len(missing)
    if missing:
        print(f"\n  No regression IN WHAT WAS COMPARED: {len(loaded)} of {total} modules "
              f"({', '.join(loaded)}).")
        print(f"  NOT compared: {', '.join(missing)} - this run says nothing about them.")
        if not INTENDED:
            print("  And 0 intended differences against a pre-patch reference is itself odd:")
            print("  the patch changes answers on purpose, so a reference that differs nowhere")
            print("  is probably not the code this package patched. Check --list.")
    else:
        print(f"\n  No regression: all {total} modules compared, and everything not meant to")
        print("  change answers exactly as it did.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
