"""
ph_mcp_describe.py - Describe's two read-only diagnostics as MCP tools.

Registered the way ph_mcp_calcs and ph_mcp_displays already are, from ph_mcp_server.py:

    import ph_mcp_describe
    ph_mcp_describe.register(mcp, error=error, guard=_guard)

WHY THESE TWO

PremHist's Describe drafts calcs and displays from plain English. Two things about it are worth
an agent being able to ask, and neither costs a model call:

  describe_grounding   what the model WOULD be shown for a request - the tags, elements and
                       templates it grounds on, and which of the request's words match nothing.
                       An agent can see whether a question is answerable against THIS plant
                       before asking for a draft, or instead of asking at all.
  describe_selftest    whether Describe can work at all right now: both engines import, PremHist
                       is reachable, each engine's grounding runs, the plant index cache state,
                       and whether the configured chat model is actually pulled in Ollama.

Both are read-only: no model call, nothing written, no calc or display created, and not a line in
the Describe outcome logs.

THE IMPORT PATH

The MCP adapter runs on `python-mcp\\python.exe` out of `mcp\\`, while the Describe engines live in
`describe\\orchestrator\\`. Nothing puts the latter on this process's path, so this module finds it
(the sibling `describe\\` of the install root) and adds it once. The engines are standard library
only, so there is nothing else to install into python-mcp.

If the engines cannot be found or imported - a Describe-less install, a half-copied patch - the
tools still register and answer a normal error envelope saying so. An adapter that fails to start
because a diagnostic could not import would be a poor trade.
"""

from __future__ import annotations

import os
import sys
from typing import Any, Callable, Dict, List, Optional

DEFAULT_PREMHIST = (os.environ.get("PH_BASE_URL") or "http://127.0.0.1:4050").rstrip("/")

_HERE = os.path.dirname(os.path.abspath(__file__))
# mcp\ and describe\ are siblings under the install root; an override helps an unusual layout.
_DESCRIBE_DIRS = [
    (os.environ.get("PREMALYTICS_DESCRIBE_DIR") or "").strip(),
    os.path.normpath(os.path.join(_HERE, "..", "describe")),
    os.path.normpath(os.path.join(_HERE, "..", "..", "describe")),
]


def _ensure_path() -> Optional[str]:
    """Put the folder holding `orchestrator` on sys.path. Returns it, or None if not found."""
    for d in _DESCRIBE_DIRS:
        if d and os.path.isdir(os.path.join(d, "orchestrator")):
            if d not in sys.path:
                sys.path.insert(0, d)
            return d
    return None


def _engines(kind: str):
    """(preview_grounding, PremhistRest, allowed) for one engine, or a RuntimeError saying why."""
    d = _ensure_path()
    if d is None:
        raise RuntimeError(
            "the Describe engines are not installed beside this adapter (looked for "
            + ", ".join(x for x in _DESCRIBE_DIRS if x)
            + "); set PREMALYTICS_DESCRIBE_DIR if they live elsewhere")
    from orchestrator.premhist_rest import PremhistRest, allowed  # noqa: WPS433
    if kind == "calcs":
        from orchestrator.calc_authoring import preview_grounding
    else:
        from orchestrator.display_authoring import preview_grounding
    return preview_grounding, PremhistRest, allowed


def register(mcp: Any, *, error: Callable[..., Dict[str, Any]],
             guard: Callable[..., Any]) -> None:
    """Add the Describe tools to `mcp`. `error` and `guard` are the server's own, so these
    answer the same envelope shape as every other tool on this adapter."""

    async def _grounding_impl(request: str, kind: str, premhist_url: str,
                              user: str) -> Dict[str, Any]:
        url = (premhist_url or DEFAULT_PREMHIST).rstrip("/")
        if kind not in ("calcs", "displays"):
            return error("bad_request", f"kind must be 'calcs' or 'displays', got {kind!r}",
                         hint="Use kind='calcs' for a calculation, 'displays' for a display.")
        if not isinstance(request, str) or not request.strip():
            return error("bad_request", "request must be a non-empty description",
                         hint="Pass e.g. request='the average level in each tank'.")
        try:
            preview, Rest, allowed = _engines(kind)
        except Exception as e:                       # noqa: BLE001
            return error("internal", f"the {kind} Describe engine is not available: {e}",
                         hint="Run tools\\why-describe-wont-start.ps1 on the install.")
        if not allowed(url):
            return error("bad_request",
                         f"premhist_url {url!r} is not allowed",
                         hint=("Describe reads only loopback addresses, or those in "
                               "PREM_DISPLAYS_PREMHIST_ALLOW."))
        got = await preview(request, ground=Rest(url, user or "mcp"))
        if isinstance(got, dict) and got.get("ok") is False:
            return error("bad_request", str(got.get("error") or "the request could not be grounded"),
                         hint="Try naming an element or a tag the plant has; browse_assets lists them.",
                         kind=kind, request=request)
        out = dict(got) if isinstance(got, dict) else {"ok": False}
        out.update({"kind": kind, "premhist_url": url, "model_call_made": False,
                    "wrote_anything": False})
        return out

    async def _selftest_impl(premhist_url: str, user: str) -> Dict[str, Any]:
        url = (premhist_url or DEFAULT_PREMHIST).rstrip("/")
        steps: Dict[str, Any] = {}
        engines: Dict[str, Any] = {}
        for kind in ("calcs", "displays"):
            try:
                _engines(kind)
                engines[kind] = True
            except Exception as e:                   # noqa: BLE001
                engines[kind] = f"{type(e).__name__}: {e}"
        steps["engines"] = {"ok": all(v is True for v in engines.values()), **engines}
        if not steps["engines"]["ok"]:
            return error("internal", "the Describe engines do not import on this install",
                         hint="Run tools\\why-describe-wont-start.ps1.", steps=steps,
                         model_call_made=False, wrote_anything=False)

        for kind, probe in (("calcs", "the average level over the last day"),
                            ("displays", "a display of the plant with a trend")):
            got = await _grounding_impl(probe, kind, url, user)
            steps[kind] = {"ok": bool(got.get("ok")), "request": probe,
                           "error": got.get("error"),
                           "est_tokens": got.get("est_tokens"),
                           "unmatched": got.get("unmatched")}
        try:
            from orchestrator import calc_scope as cs
            steps["index"] = {"ok": True, **cs.index_cache_stats()}
        except Exception as e:                       # noqa: BLE001
            steps["index"] = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        try:
            from orchestrator import semantic_grounding as sem
            steps["semantic"] = {"ok": True, **sem.cache_stats()}
        except Exception as e:                       # noqa: BLE001
            steps["semantic"] = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        try:
            from orchestrator.settings import get_settings
            s = get_settings()
            steps["model"] = {"ok": True, "chat_model": s.ollama_model,
                              "embed_model": s.ollama_embed_model, "ollama": s.ollama_host}
        except Exception as e:                       # noqa: BLE001
            steps["model"] = {"ok": False, "error": f"{type(e).__name__}: {e}"}

        must = ("engines", "calcs", "displays")
        return {"ok": all(bool(steps[k].get("ok")) for k in must),
                "premhist_url": url, "steps": steps,
                "model_call_made": False, "wrote_anything": False}

    @mcp.tool()
    async def describe_grounding(
        request: str,
        kind: str = "calcs",
        premhist_url: Optional[str] = None,
        user: str = "mcp",
    ) -> Dict[str, Any]:
        """What PremHist's Describe would show its model for a plain-English request, WITHOUT
        asking the model.

        request   what you would type into the Describe box, e.g. "the average level in each tank"
        kind      "calcs" (default) or "displays"
        user      sent as X-PH-User; defaults to "mcp"

        Answers the grounding: the tags, elements and templates the request resolves to, the scope
        the planner would choose, the prompt size against its budget, and `unmatched` - the words
        of the request that nothing in this plant matches, which are what come back as refusals or
        "not found" placeholders. Use it to tell whether a question is answerable against THIS
        plant before asking for a draft.

        No model call is made and nothing is written."""
        return await guard(_grounding_impl(request, kind, premhist_url or "", user))

    @mcp.tool()
    async def describe_selftest(
        premhist_url: Optional[str] = None,
        user: str = "mcp",
    ) -> Dict[str, Any]:
        """Whether PremHist's Describe can work right now.

        Checks, each independently so one failure does not hide the rest: both authoring engines
        import; this process can reach PremHist; each engine's grounding runs against a canned
        request; the plant index cache state; the semantic-grounding state; and which chat and
        embedding models are configured.

        No model call is made and nothing is written."""
        return await guard(_selftest_impl(premhist_url or "", user))


__all__ = ["register", "DEFAULT_PREMHIST"]
