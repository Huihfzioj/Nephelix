"""Phase 6A host-side route resolver.

Turns raw `route_finder` semgrep findings into:
  * a per-service route table (cleaned path, method, file, line,
    is_health, registered)
  * a per-service Ingress path prefix (longest common path segment)
  * the best health/readiness endpoint per service

`registered` uses the SCIP import graph: a route file that is the
primary entry module OR appears anywhere in the import graph is "wired
in"; route files absent from the import graph (orphan examples, dead
code, fixtures) are flagged `registered=False` so the synthesizer can
exclude them from Ingress.  When SCIP is unavailable we keep everything
(`registered=True`) — never lose signal to a missing optional input.
"""

from __future__ import annotations

import re

# Health/readiness/liveness path patterns, ranked best→worst.
# `health[-_ ]?check` covers /health, /healthcheck, /health-check,
# /health_check (the FastAPI template uses `/utils/health-check/`).
_HEALTH_RANK = [
    re.compile(r"^/(actuator/health|health([-_]?check)?|healthz|"
               r"_health|-/health)/?$", re.I),
    re.compile(r"^/(readyz|ready|livez|live|readiness|liveness|status)/?$", re.I),
    # segment-bounded fallback: matches `/api/health`, `/utils/health-check`,
    # `/v1/ping` but NOT `/shopping` (substring) or `/healthful-foods`.
    re.compile(r"(?:^|/)(health([-_]?check)?|healthz|ping|readyz|readiness|"
               r"livez|liveness)(?:/|$)", re.I),
]


def _clean_path(raw: str) -> str:
    """Normalize a raw $PATH capture to an absolute URL path.

    Strips quotes/backticks, Python raw-string `r` prefix, Django regex
    anchors `^`/`$`, collapses `//`, ensures a leading `/`.  Path params
    like `{id}` / `:id` / `<int:id>` / `(?P<id>\\d+)` are left as-is —
    the synthesizer only needs the prefix structure.
    """
    if not raw:
        return ""
    s = raw.strip()
    # leading raw/byte string prefixes from the source token
    s = re.sub(r"^[rRbBuUfF]+(?=['\"])", "", s)
    if len(s) >= 2 and s[0] in "'\"`" and s[-1] in "'\"`":
        s = s[1:-1]
    s = s.strip()
    if not s:
        return ""
    # Django/regex anchors
    if s.startswith("^"):
        s = s[1:]
    if s.endswith("$"):
        s = s[:-1]
    s = s.replace("\\", "")
    s = re.sub(r"/{2,}", "/", s)
    if not s.startswith("/"):
        s = "/" + s
    if len(s) > 1 and s.endswith("/"):
        s = s.rstrip("/")
    return s or "/"


def _health_score(path: str) -> int:
    """Lower = better health-endpoint candidate; 999 = not health-ish."""
    for i, rx in enumerate(_HEALTH_RANK):
        if rx.search(path):
            return i
    return 999


def _common_prefix(paths: list[str]) -> str:
    """Longest common path-segment prefix; '/' if they diverge at root."""
    seg_lists = [[seg for seg in p.split("/") if seg] for p in paths if p and p != "/"]
    if not seg_lists:
        return "/"
    common: list[str] = []
    for segs in zip(*seg_lists):
        if all(x == segs[0] for x in segs):
            common.append(segs[0])
        else:
            break
    return "/" + "/".join(common) if common else "/"


def _scip_registered_files(scip_facts: dict, svc_key: str) -> set[str] | None:
    """Set of files SCIP knows are part of the import graph for this
    service, or None when SCIP data is unavailable (→ don't filter)."""
    svcs = (scip_facts or {}).get("services") or {}
    blob = svcs.get(svc_key)
    if not isinstance(blob, dict) or not blob.get("indexer_ok"):
        return None
    ig = blob.get("import_graph")
    if not isinstance(ig, dict) or not ig:
        return None
    reg: set[str] = set(ig.keys())
    for targets in ig.values():
        for t in (targets or []):
            reg.add(t)
    pe = blob.get("primary_entry_module")
    if pe:
        reg.add(pe)
    return reg


def _is_registered(fp: str, reg_files: set[str] | None) -> bool:
    """Whether route file `fp` is wired into the SCIP import graph.

    route_finder reports ABSOLUTE paths (/repo/backend/app/api/routes/
    items.py) while SCIP keys are repo-relative (app/api/routes/
    items.py).  Compare suffix-anchored at a path-segment boundary so
    either side may be absolute or relative.  `None` reg_files → SCIP
    unavailable → don't filter (everything registered).
    """
    if reg_files is None:
        return True
    if not fp:
        return True
    a = fp.replace("\\", "/").lstrip("/")
    for k in reg_files:
        if not k:
            continue
        b = k.replace("\\", "/").lstrip("/")
        if a == b or a.endswith("/" + b) or b.endswith("/" + a):
            return True
    return False


def resolve_routes(raw_route_facts: dict, scip_facts: dict | None = None) -> dict:
    """raw_route_facts: output of run_route_extract.
    Returns {"by_service": {svc: {routes, prefix, health_path}}}."""
    out: dict = {"by_service": {}}
    services = (raw_route_facts or {}).get("services") or {}

    for svc_key, blob in services.items():
        if not isinstance(blob, dict) or blob.get("error"):
            continue
        findings = blob.get("findings") or []

        # Per-file router/blueprint/mount prefix (first one wins per file).
        file_prefix: dict[str, str] = {}
        for f in findings:
            if f.get("kind") == "route_prefix":
                fp = f.get("file") or ""
                pp = _clean_path(f.get("path") or "")
                if fp and pp and fp not in file_prefix:
                    file_prefix[fp] = pp

        reg_files = _scip_registered_files(scip_facts or {}, svc_key)

        routes: list[dict] = []
        seen: set[tuple] = set()
        for f in findings:
            if f.get("kind") != "route":
                continue
            fp = f.get("file") or ""
            path = _clean_path(f.get("path") or "")
            if not path:
                continue
            # Join the file's router/blueprint prefix if it isn't already
            # baked into the captured path.
            pref = file_prefix.get(fp, "")
            if pref and pref != "/" and not path.startswith(pref):
                joined = (pref.rstrip("/") + "/" + path.lstrip("/"))
                path = re.sub(r"/{2,}", "/", joined)
            method = (f.get("method") or "").lower()
            key = (method, path, fp)
            if key in seen:
                continue
            seen.add(key)
            registered = _is_registered(fp, reg_files)
            routes.append({
                "method":     method or "any",
                "path":       path,
                "file":       fp,
                "line":       f.get("line", 0),
                "is_health":  _health_score(path) < 999,
                "registered": registered,
            })

        if not routes:
            continue

        # Best health endpoint among REGISTERED routes (fall back to all).
        reg_routes = [r for r in routes if r["registered"]] or routes
        health_candidates = sorted(
            ((r["path"], _health_score(r["path"])) for r in reg_routes),
            key=lambda x: x[1],
        )
        health_path = (
            health_candidates[0][0]
            if health_candidates and health_candidates[0][1] < 999
            else None
        )

        # Ingress prefix priority:
        #   1. explicit router/blueprint/mount prefixes — these ARE mount
        #      points.  A single value is the service mount; MULTIPLE
        #      distinct values are SIBLING mounts (/items, /users,
        #      /utils) under a shared parent, so the service-level
        #      Ingress prefix is their COMMON ANCESTOR — never an
        #      arbitrary shortest one (picking /items would 404 every
        #      /users and /utils request).  When the siblings diverge at
        #      the root the ancestor is "/", which correctly routes the
        #      whole service (e.g. an outer `app.include_router(api,
        #      prefix=settings.API_V1_STR)` whose literal semgrep can't
        #      capture — "/" still reaches every route).
        #   2. else longest common path-segment prefix of non-health routes.
        #      If that degenerates to a full leaf route (single-route
        #      service), back off one segment so siblings still route.
        _non_health = [r["path"] for r in reg_routes if not r["is_health"]]
        # When every route is health-ish (degenerate single-purpose svc),
        # fall back to ALL routes so the Ingress prefix isn't lost to "/".
        _basis = _non_health or [r["path"] for r in reg_routes]
        if file_prefix:
            prefix = _common_prefix(list(file_prefix.values())) or "/"
        else:
            prefix = _common_prefix(_basis) or "/"
            if prefix != "/" and prefix in _basis and len(_basis) <= 1:
                parent = "/".join(prefix.split("/")[:-1])
                prefix = parent if parent else "/"

        out["by_service"][svc_key] = {
            "routes":      routes,
            "prefix":      prefix,
            "health_path": health_path,
        }

    return out
