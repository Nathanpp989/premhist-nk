"""
routes_selftest.py - one call that proves whether Describe can actually work right now.

    POST /api/describe/selftest   {"premhist_url": "http://127.0.0.1:4050", "user": "qa"}

Diagnosing a broken Describe used to mean the `POST {}` probe: a 400 meant the engine imported, a
503 meant it did not. That is a trick, not a diagnostic - it answers one bit, and only about the
import. Everything else (can this process reach PremHist? did the plant index build? is the
configured model actually pulled?) was unanswerable without typing a real request into the viewer
and waiting out a model call.

This runs the whole path up to, but not including, the model:

    engines      both authoring modules import (what /health reports, repeated here so one call
                 answers everything)
    premhist     this process can reach that PremHist, and how long it took
    calcs        the calc engine's own grounding for a canned request - scope, plan, prompt size
    displays     the display engine's own grounding - tags, elements, templates found
    index        the plant index cache: entries, hits, misses, ages, TTL
    ollama       the configured host answers, and whether the configured model is among its
                 pulled models - the one way to catch "Switch Describe model" pointing at a model
                 nobody pulled

**No model call is made**, so it costs seconds rather than minutes, and **nothing is written**:
no calc, no display, no outcome-log line. Every step is independent - PremHist being down does not
stop the Ollama check, so one call still tells you everything that is wrong rather than the first
thing.

`ok` is true only when every step that must work does. `ollama.model_pulled` being false does not
clear `ok` on its own: the model list is advisory (a custom or aliased tag may not appear), so it
is reported as a warning rather than treated as a verdict.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from typing import Any, Dict, Optional, Tuple

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

import routes_common as rc

router = APIRouter()

_FIELDS = frozenset({"premhist_url", "user"})

# Canned requests. Deliberately ordinary: they must ground on any plant without naming anything
# that only the QA example hierarchy has, so the result reflects the install and not the fixture.
CALC_PROBE = "the average level over the last day"
DISPLAY_PROBE = "a display of the plant with a trend"

OLLAMA_TIMEOUT_S = 3.0


def _ms(t0: float) -> float:
    return round((time.monotonic() - t0) * 1000, 1)


async def _step(fn) -> Dict[str, Any]:
    """Run one check, timing it, turning any failure into a reported step rather than a 500."""
    t0 = time.monotonic()
    try:
        out = await fn()
        out.setdefault("ok", True)
    except Exception as e:                                   # noqa: BLE001 - reported, never raised
        out = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    out["ms"] = _ms(t0)
    return out


def _ollama_tags(host: str, model: str) -> Dict[str, Any]:
    """`GET {host}/api/tags` - Ollama's model list. A plain GET: no inference, no tokens.

    The host comes from the service's own settings file, not from the request body, so it is
    configuration rather than caller input; it is still read with a short timeout and a capped
    read so a wedged Ollama cannot hold this call open."""
    url = host.rstrip("/") + "/api/tags"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=OLLAMA_TIMEOUT_S) as r:    # noqa: S310 - configured host
        raw = r.read(1024 * 1024)
    data = json.loads(raw.decode("utf-8", "replace") or "{}")
    names = [str(m.get("name")) for m in (data.get("models") or []) if isinstance(m, dict)]
    base = model.split(":")[0]
    return {"host": host, "models": len(names),
            "model": model,
            # An exact tag match, else the same base name under another tag, else not found.
            "model_pulled": (model in names) or any(n.split(":")[0] == base for n in names),
            "exact_tag": model in names,
            "sample": sorted(names)[:10]}


def _index_state() -> Dict[str, Any]:
    """The plant index cache, when this install has it (it arrived with the cache patch)."""
    try:
        from orchestrator import calc_scope as cs
    except Exception as e:                                   # noqa: BLE001
        return {"ok": False, "error": f"calc_scope did not import: {type(e).__name__}: {e}"}
    if not hasattr(cs, "index_cache_stats"):
        return {"ok": True, "cached": False,
                "note": "this install predates the plant index cache"}
    try:
        stats = cs.index_cache_stats()
    except Exception as e:                                   # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    return {"ok": True, "cached": True, **stats}


@router.post("/api/describe/selftest")
async def describe_selftest(req: Request) -> JSONResponse:
    rid, started = rc.new_request_id(), time.monotonic()
    body, err = await rc.read_body(req, request_id=rid)
    if err:
        return err
    err = rc.unknown_fields(body, _FIELDS, request_id=rid)
    if err:
        return err

    steps: Dict[str, Any] = {}

    # 1. The engines, by the same import the route handlers do.
    engines: Dict[str, Any] = {}
    for name in ("calcs", "displays"):
        try:
            rc.load_engine(name)
            engines[name] = True
        except Exception as e:                               # noqa: BLE001
            engines[name] = f"{type(e).__name__}: {e}"
    steps["engines"] = {"ok": all(v is True for v in engines.values()), **engines}

    # The URL is checked with the engine's own allow-list, so selftest can never be used to make
    # this process talk to somewhere a draft could not.
    premhist_url = body.get("premhist_url")
    user = body.get("user") if body.get("user") not in (None, "") else "anonymous"
    Rest = Allowed = preview_calcs = preview_displays = None
    if steps["engines"]["ok"]:
        _dc, Rest, Allowed, preview_calcs = rc.load_engine("calcs")
        _dd, _r2, _a2, preview_displays = rc.load_engine("displays")
    if Allowed is None:
        return rc.answer({"ok": False, "code": "bad_request",
                          "error": "the authoring engines do not import here, so nothing else "
                                   "could be checked",
                          "steps": steps}, request_id=rid, started=started)
    if not isinstance(premhist_url, str) or not Allowed(premhist_url):
        return rc.bad("premhist_url is not allowed (loopback or PREM_DISPLAYS_PREMHIST_ALLOW only)",
                      request_id=rid)
    if not isinstance(user, str) or not rc.USER_RE.match(user):
        return rc.bad("user must be 1-64 visible ASCII characters", request_id=rid)

    ground = Rest(premhist_url, user)

    # 2. Can this process reach that PremHist at all? The cheapest read that proves it.
    async def premhist_check() -> Dict[str, Any]:
        import asyncio
        templates = await asyncio.to_thread(ground.templates)
        out: Dict[str, Any] = {"url": premhist_url, "user": user,
                               "templates": len(list(templates or []))}
        try:
            # `sites()` returns {sites: [...], assignments: [...]} - NOT a site object. Reading it
            # as one gave a `site` of null against every real PremHist, which looked like a
            # historian with no sites configured rather than a bug in this check.
            sites = await asyncio.to_thread(ground.sites)
            rows = list((sites or {}).get("sites") or []) if isinstance(sites, dict) else []
            out["sites"] = len(rows)
            first = rows[0] if rows and isinstance(rows[0], dict) else None
            if first:
                out["site"] = first.get("name") or first.get("id")
        except Exception as e:                               # noqa: BLE001
            out["sites_warning"] = f"{type(e).__name__}: {e}"
        return out

    steps["premhist"] = await _step(premhist_check)

    # 3 and 4. Each engine's own grounding, which stops before the model.
    if steps["premhist"]["ok"]:
        async def calcs_check() -> Dict[str, Any]:
            r = await preview_calcs(CALC_PROBE, ground=ground)
            idx = r.get("index") if isinstance(r.get("index"), dict) else {}
            return {"request": CALC_PROBE, "grounded": bool(r.get("ok")),
                    "scope": r.get("scope_label") or r.get("scope"),
                    "plan": (r.get("plan") or {}).get("kind") if isinstance(r.get("plan"), dict) else r.get("plan"),
                    "elements": idx.get("elements"), "templates": idx.get("templates"),
                    "truncated": idx.get("truncated"),
                    "from_cache": idx.get("from_cache"), "index_age_s": idx.get("age_s"),
                    "prompt_chars": r.get("chars"), "est_tokens": r.get("est_tokens"),
                    "too_broad": r.get("too_broad"),
                    "would_refuse": bool(r.get("would_refuse")),
                    "reason": r.get("error") or r.get("reason")}

        async def displays_check() -> Dict[str, Any]:
            r = await preview_displays(DISPLAY_PROBE, ground=ground)
            def n(k):
                v = r.get(k)
                return len(v) if isinstance(v, (list, tuple)) else None
            return {"request": DISPLAY_PROBE, "grounded": bool(r.get("ok")),
                    "tags": n("tags"), "elements": n("elements"), "templates": n("templates"),
                    "unmatched": r.get("unmatched") or [],
                    "prompt_chars": r.get("chars"), "est_tokens": r.get("est_tokens"),
                    "too_broad": r.get("too_broad"),
                    "reason": r.get("error") or r.get("reason")}

        steps["calcs"] = await _step(calcs_check)
        steps["displays"] = await _step(displays_check)
    else:
        skipped = {"ok": False, "skipped": "PremHist could not be reached", "ms": 0.0}
        steps["calcs"] = dict(skipped)
        steps["displays"] = dict(skipped)

    # 5. The index cache, read after the grounding above so the numbers mean something.
    steps["index"] = _index_state()

    # 5b. The topology. PremHist's asset model holds containment only; `asset_links` derives peer
    # relations from attributes that name another element, plus an optional declared file. The
    # index was built by the grounding above, so this is a cache hit and costs nothing.
    async def links_check() -> Dict[str, Any]:
        from orchestrator import asset_links as al
        from orchestrator import calc_scope as cs
        here = os.path.dirname(os.path.abspath(__file__))     # this file lives in describe/
        out: Dict[str, Any] = {"declared_file": al.declared_path(here), "env": al.LINKS_ENV}
        if steps["premhist"].get("ok"):
            idx = await cs.build_index(ground)
            out.update(cs.links_summary(idx))
        else:
            # Said, not left to inference. Without this the step answers `ok: true` and no count,
            # which reads like a plant with no topology rather than a check that never ran - the
            # distinction every other part of this package is careful about.
            out["skipped"] = "PremHist could not be reached, so no topology was read"
        return out

    steps["connections"] = await _step(links_check)

    # 5b-ii. The asset model and the historian disagreeing about an attribute's units. PremHist
    # holds both - the template's declaration and the bound tag's engineering units - and
    # compares neither. Drafting takes the tag's, which is right, so the disagreement is
    # invisible: a person reading the model is misled, and the plant's unit convention is
    # learned from the tags, so a tag that correctly matches the DECLARATION elsewhere is the
    # one that gets questioned. Free here: the index is already built.
    async def units_check() -> Dict[str, Any]:
        from orchestrator import calc_scope as cs
        from orchestrator.calc_authoring import _unit_class
        out: Dict[str, Any] = {}
        if not steps["premhist"].get("ok"):
            out["skipped"] = "PremHist could not be reached, so no attribute units were read"
            return out
        idx = await cs.build_index(ground)
        if idx is None:
            out["skipped"] = "no plant index, so no attribute units were read"
            return out
        bad = idx.unit_disagreements(_unit_class)
        out["disagreements"] = len(bad)
        out["examples"] = [f"{d['template']}.{d['attribute']} is declared {d['declared']} "
                           f"but {d['tag']} reports {d['actual']}" for d in bad[:5]]
        # The standard, and what does not hold to it. An attribute read in one unit on nine
        # assets and another on the tenth is a plant finding, not a Describe one - and until
        # there was a standard it also made the nine unenforceable.
        std = idx.unit_standard(_unit_class)
        off = [(k, d) for k, d in std.items() if d["outliers"]]
        # Firm and weak are reported apart, because they call for different things: one asset in
        # two hundred is a plant error worth chasing, one in three is a coin toss - and only a
        # firm standard refuses anything.
        firm = [(k, d) for k, d in off if d.get("firm")]
        weak = [(k, d) for k, d in off if not d.get("firm")]
        out["standards"] = len(std)
        out["firm_standards"] = sum(1 for _k, d in std.items() if d.get("firm"))
        out["off_standard"] = sum(len(d["outliers"]) for _k, d in firm)
        out["too_few_to_judge"] = sum(len(d["outliers"]) for _k, d in weak)
        out["off_standard_examples"] = [
            f"{d['name']} is {d['units']} on {d['count']} of {d['total']}, but "
            f"{o['where']} reads {o['units']}"
            for _k, d in firm[:5] for o in d["outliers"][:1]]
        warn = []
        if bad:
            warn.append(f"{len(bad)} attribute(s) declare units of a different kind than the "
                        f"tag bound to them; drafting uses the tag's")
        if out["off_standard"]:
            warn.append(f"{out['off_standard']} tag(s) do not hold to the unit their attribute "
                        f"uses everywhere else")
        if out["too_few_to_judge"]:
            warn.append(f"{out['too_few_to_judge']} more differ, on attributes with too few "
                        f"assets to say which reading is the right one")
        if warn:
            out["warning"] = "; ".join(warn)
        return out

    steps["attribute_units"] = await _step(units_check)

    # 5b-iii. What this plant reads each QUANTITY in. The step above reports the standard for an
    # attribute NAME; the guards ask a different question - what does this plant read a "head" or
    # a "level" in - and nothing reported that, though it is what decides whether a binding is
    # accepted, questioned, or (since r35) allowed to overrule the static vocabulary outright.
    # A site reading this can see that "head: % on 4 attributes, unanimous" is why Describe
    # accepts a head in % here and would question one in kPa. Computed from the same rows and the
    # same helper the guards use, so the report cannot drift from the behaviour.
    async def convention_check() -> Dict[str, Any]:
        from orchestrator import calc_scope as cs
        from orchestrator import thresholds as thr
        from orchestrator.calc_authoring import _unit_class, MIN_OVERRIDE_SUPPORT
        out: Dict[str, Any] = {}
        if not steps["premhist"].get("ok"):
            out["skipped"] = "PremHist could not be reached, so no convention was read"
            return out
        idx = await cs.build_index(ground)
        if idx is None:
            out["skipped"] = "no plant index, so no convention was read"
            return out
        conv = cs.plant_conventions(idx, _unit_class, MIN_OVERRIDE_SUPPORT)
        out["quantities"] = len(conv)
        out["unanimous"] = sum(1 for c in conv if c["unanimous"])
        out["split"] = sum(1 for c in conv if not c["unanimous"])
        out["min_support_to_override"] = MIN_OVERRIDE_SUPPORT
        out["examples"] = [
            f"{c['quantity']}: {', '.join(c['units'])} on {c['support']} attribute(s)"
            + ("" if c["unanimous"] else " - split, so it settles nothing")
            for c in conv[:8]]
        split = [c for c in conv if not c["unanimous"]]
        if split:
            out["warning"] = (
                f"{len(split)} quantity word(s) are read in more than one dimension here "
                f"({', '.join(c['quantity'] for c in split[:5])}); Describe will not question a "
                f"binding in either, because a split plant states no convention")
        return out

    steps["plant_convention"] = await _step(convention_check)

    # 5c. The data-backed check on a draft. State only: the pass itself runs beside a draft, and
    # the selftest makes no model call, so there is nothing to draft here.
    async def evidence_check() -> Dict[str, Any]:
        from orchestrator import calc_evidence as ce
        return {"enabled": ce.enabled(), "window": ce.window(),
                "dry_run": ce.dry_run_enabled(), "budget_s": ce.budget_s(),
                "reads_available": {k: callable(getattr(ground, k, None))
                                    for k in ("calcs", "frames", "dry_run_calc")}}

    steps["evidence"] = await _step(evidence_check)

    # 6. Ollama: reachable, and is the configured model actually pulled?
    async def ollama_check() -> Dict[str, Any]:
        import asyncio
        from orchestrator.settings import get_settings
        s = get_settings()
        return await asyncio.to_thread(_ollama_tags, s.ollama_host, s.ollama_model)

    steps["ollama"] = await _step(ollama_check)

    must_pass = ("engines", "premhist", "calcs", "displays", "ollama")
    ok = all(bool(steps.get(k, {}).get("ok")) for k in must_pass)
    warnings = []
    if steps["ollama"].get("ok") and steps["ollama"].get("model_pulled") is False:
        warnings.append(f"the configured model {steps['ollama'].get('model')!r} is not among "
                        f"Ollama's pulled models - use Switch Describe model, or pull it")
    if steps["ollama"].get("ok") and steps["ollama"].get("model_pulled") \
            and not steps["ollama"].get("exact_tag"):
        warnings.append("the configured model matches only by base name, not by exact tag")
    try:
        from orchestrator import semantic_grounding as sem
        from orchestrator.settings import get_settings
        st = get_settings()
        steps["semantic"] = {"ok": True, **sem.cache_stats(),
                             "embed_model": st.ollama_embed_model,
                             "chat_model": st.ollama_model}
        if sem.enabled() and st.ollama_embed_model == st.ollama_model:
            warnings.append("semantic grounding is on but ORCH_OLLAMA_EMBED_MODEL is unset, so it "
                            "is embedding with the chat model; pull a purpose-built embedder "
                            "(nomic-embed-text) and set it for usable similarity")
    except Exception:                                    # noqa: BLE001
        pass
    if steps["calcs"].get("truncated"):
        warnings.append("the plant index was truncated: this plant is larger than the index cap, "
                        "so Describe reasons about part of it")
    # A topology that is configured and quietly ignored is the failure asset_links exists to
    # avoid, so an unresolved reference is said out loud rather than left in the step's numbers.
    conn = steps.get("connections") or {}
    if conn.get("unresolved"):
        warnings.append(f"{conn['unresolved']} asset connection(s) name something that is not an "
                        f"element, so they are not in the topology: {'; '.join(conn.get('examples') or [])}")
    if conn.get("truncated"):
        warnings.append("the asset topology hit its cap, so part of it is not grounded")

    return rc.answer({"ok": ok, "kind": "selftest", "steps": steps, "warnings": warnings,
                      "model_call_made": False, "wrote_anything": False},
                     request_id=rid, started=started)
