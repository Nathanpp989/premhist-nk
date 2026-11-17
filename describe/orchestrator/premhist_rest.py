"""
premhist_rest.py — a read-only, JSON-only client of ONE PremHist base URL (D5 grounding).

design_displays.md §6.1. The "describe a display" engine (`display_authoring.draft_display`)
grounds the model in what exists — tags, elements, templates — and this is the `ground` object
UI3 hands it, bound to the `premhist_url` ph-server forwarded. The rules that make it safe to
point at a URL that arrived in a request body:

- `allowed(url, allow=())` is true only for an `http://` URL whose host is loopback
  (`127.0.0.0/8`, `::1`, `localhost`) or appears in `allow` / env `PREM_DISPLAYS_PREMHIST_ALLOW`
  (a comma list). No userinfo, query or fragment. The UI3 route refuses anything else, and the
  constructor here refuses it too (defence in depth).
- It only ever GETs (`/api/v1/points`, `/api/v1/assets/{path,elements,search,templates}`,
  `/api/v1/sites`, `/api/v1/calcs/{catalog,<id>}`), with ONE exception: PremCalc drafting (C4,
  design_calc.md §10.22) POSTs `/api/v1/calcs/validate`, which writes nothing. Any other
  method or path is refused in `_call` before a socket is opened.
- It never follows a redirect and never uses a proxy (an environment proxy would turn a loopback
  call into an outbound one — this system is air-gapped).
- 10 s timeout per call; responses are JSON (anything else is an error); bodies are capped.

Standard library only (`urllib`). The PremHist wire is PremHist/API.md §3 (points search) and §9
(the asset hierarchy).
"""

from __future__ import annotations

import ipaddress
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Iterable, List, Optional

TIMEOUT_S = 10.0
MAX_BODY_BYTES = 16 * 1024 * 1024
ALLOW_ENV = "PREM_DISPLAYS_PREMHIST_ALLOW"
# The only non-GET calls this client may make: write-free by PremHist's contract.
_WRITE_FREE_POSTS = frozenset({("POST", "/api/v1/calcs/validate"),
                               # a lookup that happens to be a POST because its argument is a
                               # list of names too long for a query string; it creates nothing
                               ("POST", "/api/v1/points/resolve")})
# `POST /api/v1/calcs/dry_run` runs a draft over stored history, which is the one check that sees
# DATA rather than the document (`calc_evidence`). It changes no calc, writes no frame and raises
# no alert, but PremHist keeps the dry run's id so `approve` can quote it - so it is not write-free
# and does not belong in the set above. It is permitted only while the feature is switched on,
# which keeps this client provably read-only by default: with ORCH_CALC_DRY_RUN unset, a stray
# call to it is still refused here rather than merely unused.
DRY_RUN_ENV = "ORCH_CALC_DRY_RUN"
_OPT_IN_POSTS = frozenset({("POST", "/api/v1/calcs/dry_run")})


def _opt_in_allowed() -> bool:
    raw = (os.environ.get(DRY_RUN_ENV) or "").strip().lower()
    return bool(raw) and raw not in ("0", "off", "false", "no")


class PremhistError(RuntimeError):
    """A PremHist call that failed: `code` is PremHist's error code (API.md §2) when it sent
    one, else `unreachable` / `not_json` / `redirect`; `status` the HTTP status (0 = none)."""

    def __init__(self, code: str, message: str, status: int = 0,
                 detail: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.detail = detail or {}


def _env_allow() -> List[str]:
    raw = os.environ.get(ALLOW_ENV, "") or ""
    return [h.strip() for h in raw.split(",") if h.strip()]


def _host_is_loopback(host: str) -> bool:
    h = host.strip().lower()
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def allowed(url: str, allow: Iterable[str] = ()) -> bool:
    """True only for an `http://` URL whose host is loopback or listed.

    `allow` (plus env `PREM_DISPLAYS_PREMHIST_ALLOW`, a comma list) names extra hosts, matched
    case-insensitively; an entry may carry a port (`historian1:4050`), and then the URL's port
    must match it too. A URL with userinfo, a query or a fragment is refused."""
    if not isinstance(url, str) or not url:
        return False
    try:
        u = urllib.parse.urlsplit(url.strip())
        host = u.hostname
        port = u.port  # raises ValueError for a bad port
    except ValueError:
        return False
    if u.scheme != "http" or not host:
        return False
    if u.username is not None or u.password is not None or "@" in u.netloc:
        return False
    if u.query or u.fragment:
        return False
    if _host_is_loopback(host):
        return True
    host_l = host.lower()
    for entry in list(allow or ()) + _env_allow():
        e = str(entry).strip().lower()
        if not e:
            continue
        if e.startswith("[") and "]" in e:          # [v6]:port
            e_host, _, rest = e[1:].partition("]")
            e_port = rest[1:] if rest.startswith(":") else ""
        elif e.count(":") == 1:
            e_host, _, e_port = e.partition(":")
        else:
            e_host, e_port = e, ""
        if e_host != host_l:
            continue
        if e_port and (port is None or str(port) != e_port):
            continue
        return True
    return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        raise PremhistError("redirect", f"PremHist answered a redirect ({code}); not followed",
                            status=int(code))


class PremhistRest:
    """A JSON-only GET client of one PremHist (`base_url`, e.g. `http://127.0.0.1:4050`),
    sending `X-PH-User: user` on every call. Duck-typed `ground` for `draft_display` and
    `calc_authoring.draft_calc` (whose default `validate` is `validate_calc`)."""

    def __init__(self, base_url: str, user: str, *, allow: Iterable[str] = (),
                 timeout_s: float = TIMEOUT_S) -> None:
        if not allowed(base_url, allow):
            raise ValueError(f"PremHist URL not allowed (loopback or {ALLOW_ENV} only): {base_url!r}")
        self.base_url = base_url.strip().rstrip("/")
        self.user = (user or "anonymous").strip() or "anonymous"
        self.timeout_s = float(timeout_s)
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    # ── transport ───────────────────────────────────────────────────────
    def _get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        return self._call("GET", path, params)

    def _call(self, method: str, path: str, params: Optional[Dict[str, Any]] = None,
              body: Any = None) -> Any:
        q = {k: v for k, v in (params or {}).items() if v is not None}
        url = self.base_url + path + (("?" + urllib.parse.urlencode(q)) if q else "")
        headers = {"Accept": "application/json", "X-PH-User": self.user}
        data_out: Optional[bytes] = None
        if method != "GET":
            # The one POST this client makes unconditionally is the write-free
            # `POST /api/v1/calcs/validate` (PremCalc C4 drafting, design_calc.md §10.22) —
            # enforced, not just conventional. The dry run is permitted only when switched on.
            if (method, path) not in _WRITE_FREE_POSTS \
                    and not ((method, path) in _OPT_IN_POSTS and _opt_in_allowed()):
                raise PremhistError("refused", f"{method} {path} is not a call this read-only client makes"
                                    + (f" (set {DRY_RUN_ENV}=1 to allow the dry run)"
                                       if (method, path) in _OPT_IN_POSTS else ""))
            data_out = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data_out, method=method, headers=headers)
        try:
            with self._opener.open(req, timeout=self.timeout_s) as r:  # noqa: S310 - allow-listed
                status = int(getattr(r, "status", 200) or 200)
                body = r.read(MAX_BODY_BYTES + 1)
        except PremhistError:
            raise
        except urllib.error.HTTPError as e:
            status = int(e.code)
            try:
                body = e.read(MAX_BODY_BYTES + 1)
            except Exception:
                body = b""
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise PremhistError("unreachable", f"PremHist at {self.base_url} did not answer: {e}") from e
        if len(body) > MAX_BODY_BYTES:
            raise PremhistError("limit", f"PremHist reply to {path} is over {MAX_BODY_BYTES} bytes",
                                status=status)
        try:
            data = json.loads(body.decode("utf-8")) if body else None
        except (UnicodeDecodeError, ValueError) as e:
            raise PremhistError("not_json", f"PremHist reply to {path} is not JSON", status=status) from e
        if status >= 400 or (isinstance(data, dict) and data.get("ok") is False):
            d = data if isinstance(data, dict) else {}
            raise PremhistError(str(d.get("code") or "http_error"),
                                str(d.get("error") or f"HTTP {status} from {path}"),
                                status=status, detail=d.get("detail") if isinstance(d.get("detail"), dict) else None)
        return data

    # ── the five grounding reads ────────────────────────────────────────
    def search_points(self, q: str, limit: int = 20) -> List[Dict[str, Any]]:
        """`GET /api/v1/points?q=&limit=&with=latest,states` → the points (API.md §3)."""
        data = self._get("/api/v1/points", {"q": q, "limit": int(limit), "with": "latest,states"})
        return list((data or {}).get("points") or [])

    def element_by_path(self, path: str) -> Optional[Dict[str, Any]]:
        """`GET /api/v1/assets/path?path=` → the Element, or None when nothing is there."""
        try:
            return self._get("/api/v1/assets/path", {"path": path})
        except PremhistError as e:
            if e.code in ("unknown_asset", "bad_request"):
                return None
            raise

    def children(self, element_id: Optional[int]) -> List[Dict[str, Any]]:
        """`GET /api/v1/assets/elements?parent=<id>` → its children (None = the roots)."""
        params = {} if element_id is None else {"parent": int(element_id)}
        data = self._get("/api/v1/assets/elements", params)
        return list((data or {}).get("elements") or [])

    def search_elements(self, q: Optional[str] = None, template_id: Optional[int] = None,
                        under_id: Optional[int] = None, limit: int = 40) -> List[Dict[str, Any]]:
        """`GET /api/v1/assets/search` (`q`, `template`, `under`, `limit`) → elements, path order."""
        params: Dict[str, Any] = {"limit": max(1, int(limit))}
        if q:
            params["q"] = q
        if template_id is not None:
            params["template"] = int(template_id)
        if under_id is not None:
            params["under"] = int(under_id)
        data = self._get("/api/v1/assets/search", params)
        return list((data or {}).get("elements") or [])

    def point(self, point_id: int) -> Optional[Dict[str, Any]]:
        """`GET /api/v1/points/{id}?with=latest,states` → the point, or None when it does not exist
        (D5.2: the compact view names bound tags, never "point #N")."""
        try:
            return self._get(f"/api/v1/points/{int(point_id)}", {"with": "latest,states"})
        except PremhistError as e:
            if e.code in ("unknown_tag", "bad_request"):
                return None
            raise

    def points(self, point_ids: Iterable[int]) -> Dict[int, Dict[str, Any]]:
        """Several points by id (one `point` call each; PremHist has no batch-by-id read) →
        {id: point}, the missing ones left out."""
        out: Dict[int, Dict[str, Any]] = {}
        for pid in point_ids:
            try:
                i = int(pid)
            except (TypeError, ValueError):
                continue
            if i in out:
                continue
            p = self.point(i)
            if isinstance(p, dict):
                out[i] = p
        return out

    def images(self, q: Optional[str] = None, limit: int = 1000) -> List[Dict[str, Any]]:
        """`GET /api/v1/displays/images?q=&limit=` → the image library (name, sha256, …)."""
        params: Dict[str, Any] = {"limit": max(1, int(limit))}
        if q:
            params["q"] = q
        data = self._get("/api/v1/displays/images", params)
        return list((data or {}).get("images") or [])

    def templates(self) -> List[Dict[str, Any]]:
        """`GET /api/v1/assets/templates` → every template with its attribute definitions."""
        data = self._get("/api/v1/assets/templates")
        return list((data or {}).get("templates") or [])

    # ── PremCalc drafting (C4, design_calc.md §10.22; PremHist/API.md §9, §11) ──
    def template(self, template_id: int) -> Optional[Dict[str, Any]]:
        """`GET /api/v1/assets/templates/{id}` → the Template (attribute defs with kind, units,
        category), or None when it does not exist."""
        try:
            return self._get(f"/api/v1/assets/templates/{int(template_id)}")
        except PremhistError as e:
            if e.code in ("unknown_asset", "bad_request"):
                return None
            raise

    def template_elements(self, template_id: int) -> List[int]:
        """`GET /api/v1/assets/templates/{id}/elements` → the ids of its elements, by id."""
        data = self._get(f"/api/v1/assets/templates/{int(template_id)}/elements")
        return [int(i) for i in (data or {}).get("elements") or [] if isinstance(i, int)]

    def element(self, element_id: int) -> Optional[Dict[str, Any]]:
        """`GET /api/v1/assets/elements/{id}` → the Element (its attributes with the bound tag's
        eng units), or None when it does not exist."""
        try:
            return self._get(f"/api/v1/assets/elements/{int(element_id)}")
        except PremhistError as e:
            if e.code in ("unknown_asset", "bad_request"):
                return None
            raise

    def catalog(self) -> Dict[str, Any]:
        """`GET /api/v1/assets` -> `{version, elements}`: the asset catalog's version counter and
        how many elements it holds.

        One cheap read that says whether the plant has changed. The endpoint already existed and
        `mcp/seed_assets.py` already prints from it ("catalog version N"); there was simply no
        method here, so the plant index had nothing to key on and expired on a timer instead -
        rebuilding an unchanged plant every minute at ~52 round trips, while serving a changed one
        stale for up to a minute. See `calc_scope.build_index`."""
        data = self._get("/api/v1/assets") or {}
        return {"version": data.get("version"), "elements": data.get("elements")}

    def sites(self) -> Dict[str, Any]:
        """`GET /api/v1/sites` → `{sites: [Site + history], assignments: [{element, history}]}`
        (the zone and the shift pattern of every site, API.md §11.7)."""
        data = self._get("/api/v1/sites") or {}
        return {"sites": list(data.get("sites") or []), "assignments": list(data.get("assignments") or [])}

    def calc(self, calc_id: int) -> Optional[Dict[str, Any]]:
        """`GET /api/v1/calcs/{id}` → the Calc (name, scope, the caller's draft), or None."""
        try:
            return self._get(f"/api/v1/calcs/{int(calc_id)}")
        except PremhistError as e:
            if e.code in ("unknown_calc", "bad_request"):
                return None
            raise

    def calc_catalog(self) -> Dict[str, Any]:
        """`GET /api/v1/calcs/catalog` → the closed vocabulary: functions, units, time tokens,
        trigger forms, output options, problem codes, limits (API.md §11.9)."""
        return self._get("/api/v1/calcs/catalog") or {}

    def validate_calc(self, document: Dict[str, Any], calc: Optional[int] = None) -> Dict[str, Any]:
        """`POST /api/v1/calcs/validate {document, calc?}` → `{canonical, canonical_document, hash,
        problems, readback, lookback, instances, cost}` (API.md §11.4). Writes nothing: it is the
        only POST this client makes (the deterministic judge of a drafted calc)."""
        body: Dict[str, Any] = {"document": document}
        if calc is not None:
            body["calc"] = int(calc)
        return self._call("POST", "/api/v1/calcs/validate", None, body) or {}

    def displays(self, q: Optional[str] = None, *, archived: Optional[bool] = None,
                 limit: int = 1000) -> List[Dict[str, Any]]:
        """`GET /api/v1/displays?[q=][&archived=]&limit=` → the displays (`{displays: [...]}`).

        `archived` matters and is not a detail: `seed_examples.seed_displays` queries this endpoint
        TWICE, the second time with `archived=true`, because an archived display still collides on
        name. A duplicate check that asked once would report "no duplicate" about a plant that has
        one, archived, and PremHist would then refuse the save."""
        params: Dict[str, Any] = {"limit": max(1, int(limit))}
        if q:
            params["q"] = q
        if archived is not None:
            params["archived"] = "true" if archived else "false"
        data = self._get("/api/v1/displays", params)
        return list((data or {}).get("displays") or [])

    def resolve_points(self, dataset: str, names: Iterable[str]) -> List[Optional[Dict[str, Any]]]:
        """`POST /api/v1/points/resolve {dataset, names}` → the points, in order, `None` where a
        name does not exist (`mcp/seed_assets.resolve` uses the same call).

        The batch read `points()` says PremHist does not have. That remark is true of ids and not
        of names: this resolves a whole list in one round trip, where `points()` spends one GET per
        id. Write-free despite being a POST - it looks up, it does not create - so it sits in
        `_WRITE_FREE_POSTS` beside `validate`."""
        want = [str(n) for n in names or () if str(n).strip()]
        if not want:
            return []
        got = self._call("POST", "/api/v1/points/resolve",
                         None, {"dataset": str(dataset), "names": want}) or {}
        out = got.get("points")
        return list(out) if isinstance(out, list) else []

    def calcs(self, limit: int = 1000, *, archived: Optional[bool] = None) -> List[Dict[str, Any]]:
        """`GET /api/v1/calcs?limit=[&archived=]` → every calc on this historian (`{calcs: [...]}`).

        `archived` is sent only when asked for. Displays demonstrably support it
        (`seed_examples.seed_displays`); whether calcs do is not something this package can show,
        so the caller tries it and tolerates a refusal rather than this method assuming either way.

        The limit is not optional in practice: without one PremHist serves its default page, and
        `seed_examples.seed_calcs` had the same bug — the names past the first page were invisible,
        so it re-imported them every start. A draft is checked against this list for a calc that
        already does the same job; a page-one answer would say "no duplicate" about a plant that
        has one."""
        params: Dict[str, Any] = {"limit": max(1, int(limit))}
        if archived is not None:
            params["archived"] = "true" if archived else "false"
        data = self._get("/api/v1/calcs", params)
        return list((data or {}).get("calcs") or [])

    def dry_run_calc(self, document: Dict[str, Any], *, calc: Optional[int] = None,
                     from_: str = "-15m", to: str = "now") -> Dict[str, Any]:
        """`POST /api/v1/calcs/dry_run {document, calc?, from, to}` → `{dry_run_id, hash,
        problems, …}`: the calc actually run over stored history, which is the only check that
        sees DATA rather than the document (API.md §11; `seed_examples.seed_calcs` uses the same
        call before approving).

        **This is the one call in this client that is not read-only.** A dry run is given an id
        that PremHist keeps, because `POST /api/v1/calcs/{id}/approve` quotes it. It changes no
        calc, writes no frame and raises no alert — but it is not nothing, so `calc_evidence`
        leaves it OFF unless `ORCH_CALC_DRY_RUN` says otherwise, and nothing else here calls it."""
        body: Dict[str, Any] = {"document": document, "from": from_, "to": to}
        if calc is not None:
            body["calc"] = int(calc)
        return self._call("POST", "/api/v1/calcs/dry_run", None, body) or {}

    def frames(self, from_: str, to: str, *, calc: Optional[int] = None,
               element: Optional[int] = None, open: Optional[bool] = None,
               limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """`GET /api/v1/frames?from=&to=[&calc=][&element=][&open=][&limit=]` → the stored event
        frames overlapping the range (API.md §11, C5 seam §9; the UI3 Explore lane bridge)."""
        params: Dict[str, Any] = {"from": from_, "to": to}
        if calc is not None:
            params["calc"] = int(calc)
        if element is not None:
            params["element"] = int(element)
        if open is not None:
            params["open"] = "true" if open else "false"
        if limit is not None:
            params["limit"] = int(limit)
        data = self._get("/api/v1/frames", params)
        return list((data or {}).get("frames") or [])


__all__ = ["PremhistRest", "PremhistError", "allowed", "ALLOW_ENV", "TIMEOUT_S"]
