"""Sandbox-side route finder (Phase 6A).

Runs semgrep with the pre-installed route rule set in
`/opt/helex/semgrep_rules/routes/` over each service path and returns the
raw route findings as gzip+base64 framed JSON (same transport / structure
as edge_finder).

Per finding:
    {
      "rule_id": "helex-route-py-decorator",
      "kind":    "route" | "route_prefix",
      "fw":      "fastapi-flask" | "spring" | ...,
      "method":  "get" | "POST" | "" (verb from $METHOD/$M, may be empty),
      "path":    "/users/{id}" (raw $PATH text, quotes/anchors NOT stripped),
      "file":    "app/api/routes/users.py",
      "line":    42,
      "snippet": "@router.get(\"/users/{id}\")",
    }

Path-string cleanup, router/blueprint prefix joining, health-endpoint
selection and the SCIP registered-vs-defined cross-ref all live host-side
in `route_resolver.py` — keeps this script dumb and the heuristics
iterable without an image rebuild.
"""

import os
import sys
import json
import gzip
import base64
import subprocess
import time
import traceback

REPO_ROOT = "/repo"
RULES_DIR = "/opt/helex/semgrep_rules/routes/"
SEMGREP_TIMEOUT = 300  # per service


def _run_semgrep(target_dir):
    t0 = time.time()
    try:
        r = subprocess.run(
            [
                "semgrep", "--config", RULES_DIR,
                "--json", "--quiet",
                "--no-git-ignore",
                "--metrics", "off",
                "--disable-version-check",
                target_dir,
            ],
            capture_output=True, timeout=SEMGREP_TIMEOUT, check=False,
        )
        ms = int((time.time() - t0) * 1000)
        if not r.stdout:
            err = (r.stderr or b"").decode("utf-8", errors="replace")[:400]
            return None, "no stdout (exit {}): {}".format(r.returncode, err), ms
        try:
            return json.loads(r.stdout), None, ms
        except Exception as e:
            return None, "json parse: {}".format(e), ms
    except subprocess.TimeoutExpired:
        return None, "timeout after {}s".format(SEMGREP_TIMEOUT), \
               int((time.time() - t0) * 1000)


import re as _re

# Verb tokens for method derivation from a raw source line.
_VERB_RE = _re.compile(
    r"""(?:
          @(?P<spring>Get|Post|Put|Delete|Patch|Request)Mapping\b   # Spring
        | @(?P<nest>Get|Post|Put|Delete|Patch|Head|Options|All)\s*\( # NestJS
        | \.(?P<call>get|post|put|delete|patch|head|options|all|use)\s*\(  # py/js/go method
        | \b(?P<bare>GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS|Any)\s*\(       # gin/echo upper
        | \b(?P<django>path|re_path|url)\s*\(                          # django urlconf
        | \.(?P<go2>Handle|HandleFunc|Mount|Route|Group)\s*\(          # chi/mux/net-http
    )""",
    _re.VERBOSE,
)
# First string literal in a line: "...", '...', `...`, optional r/b/u/f prefix.
_STR_RE = _re.compile(r"""[rRbBuUfF]?(['"`])(.*?)\1""")


def _mv(mvars, *keys):
    """First non-empty metavar value across the given keys / version drift."""
    for k in keys:
        if k not in mvars:
            continue
        mv = mvars[k] or {}
        v = mv.get("abstract_content") or ""
        if not v:
            pv = mv.get("propagated_value")
            if isinstance(pv, dict):
                v = pv.get("svalue_abstract_content") or ""
            elif isinstance(pv, str):
                v = pv
        if not v:
            v = mv.get("content") or ""
        if v:
            return v
    return ""


def _read_src_lines(path, start_line, end_line):
    """Read the matched source span from disk (route_finder runs in the
    sandbox where /repo files exist).  semgrep reliably reports file +
    line even on builds whose JSON omits metavars/lines — so this is the
    version-independent path/method source of truth."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError:
        return ""
    s = max(0, (start_line or 1) - 1)
    # Decorators/route calls span 1-3 lines; cap the window.
    e = min(len(lines), max(s + 1, (end_line or start_line or 1)))
    e = min(e, s + 3)
    return " ".join(ln.strip() for ln in lines[s:e])


def _derive_method(text):
    """Map a raw matched line to an HTTP verb (lowercase) or ''."""
    m = _VERB_RE.search(text or "")
    if not m:
        return ""
    if m.group("spring"):
        v = m.group("spring")
        return "any" if v == "Request" else v.lower()
    if m.group("nest"):
        return m.group("nest").lower()
    if m.group("call"):
        return m.group("call").lower()
    if m.group("bare"):
        return m.group("bare").lower()
    if m.group("django"):
        return "any"
    if m.group("go2"):
        return "any"
    return ""


def _derive_path(text):
    """First string-literal argument that looks like a URL path."""
    for _q, val in _STR_RE.findall(text or ""):
        v = val.strip()
        # Path-like heuristic.  Accept:
        #   * leading '/' or '^'                (FastAPI/Express/regex)
        #   * contains '/'                      (Django "admin/", "api/v1/")
        #   * a bare url-safe segment           (Spring/NestJS "users",
        #                                        Django "admin/" trailing /)
        # Reject anything with whitespace (handler refs, code, prose).
        if not v or any(c.isspace() for c in v):
            continue
        if (v.startswith(("/", "^"))
                or "/" in v
                or _re.match(r"^[\w:{}<>().*\-]+$", v)):
            return v
    return ""


def _extract_findings(doc):
    out = []
    for r in (doc.get("results") or []):
        rule_id = r.get("check_id") or ""
        hx = rule_id.find("helex-route-")
        if hx != -1:
            rule_id = rule_id[hx:]
        extra = r.get("extra") or {}
        meta = extra.get("metadata") or {}
        mvars = extra.get("metavars") or {}

        method = _mv(mvars, "$METHOD", "$M")
        path = _mv(mvars, "$PATH")
        snippet = extra.get("lines") or ""
        fpath = r.get("path") or ""
        sline = (r.get("start") or {}).get("line", 0)
        eline = (r.get("end") or {}).get("line", sline)

        # Robust fallback.  This semgrep build does NOT populate
        # metavars, and `extra.lines` is actively MISLEADING: for a
        # decorated route it returns the decorated function's docstring
        # line ("requires login"), not the `@router.get(...)` decorator.
        # So we must NOT trust `snippet` — always read the real source by
        # line number (semgrep's start.line IS correct, pointing at the
        # decorator).  `snippet` is only a last resort if the file read
        # fails entirely.
        if not path or not method:
            src = _read_src_lines(fpath, sline, eline)
            if not src:
                src = snippet
            if not path:
                path = _derive_path(src)
            if not method:
                method = _derive_method(src)

        out.append({
            "rule_id": rule_id,
            "kind":    meta.get("helex_kind") or "route",
            "fw":      meta.get("helex_fw") or "",
            "method":  method[:16],
            "path":    path[:300],
            "file":    r.get("path") or "",
            "line":    (r.get("start") or {}).get("line", 0),
            "snippet": snippet[:200],
        })
    return out


def main():
    if len(sys.argv) < 2:
        service_paths = []
    else:
        try:
            service_paths = json.loads(base64.b64decode(sys.argv[1]).decode())
        except Exception:
            service_paths = []

    out = {
        "rules_ok":    os.path.isdir(RULES_DIR),
        "rule_errors": [],
        "services":    {},
    }
    if not out["rules_ok"]:
        out["rule_errors"].append("rules dir missing: " + RULES_DIR)

    for sp in service_paths:
        key = sp or "."
        full = REPO_ROOT if sp in ("", ".") else os.path.join(REPO_ROOT, sp.strip("/"))
        if not os.path.isdir(full):
            out["services"][key] = {
                "error": "not a directory: " + full,
                "findings": [], "files_scanned": 0, "duration_ms": 0,
            }
            continue
        res = _run_semgrep(full)
        if isinstance(res, tuple) and len(res) == 3:
            sdoc, err, ms = res
        else:
            sdoc, err, ms = None, "unexpected runner result", 0
        if sdoc is None:
            out["services"][key] = {
                "error": err, "findings": [], "files_scanned": 0,
                "duration_ms": ms,
            }
            continue
        out["services"][key] = {
            "error":         None,
            "findings":      _extract_findings(sdoc),
            "files_scanned": len((sdoc.get("paths") or {}).get("scanned") or []),
            "duration_ms":   ms,
        }

    raw = json.dumps(out, ensure_ascii=False).encode()
    payload = base64.b64encode(gzip.compress(raw, compresslevel=6)).decode()
    sys.stdout.write("||GZ:")
    for i in range(0, len(payload), 160):
        sys.stdout.write(payload[i:i+160])
        sys.stdout.write("\n")
    sys.stdout.write("||\n")


try:
    main()
except Exception:
    tb = traceback.format_exc()
    try:
        raw = json.dumps({"rules_ok": False, "rule_errors": [],
                          "services": {}, "fatal_error": tb[:4000]}).encode()
        payload = base64.b64encode(gzip.compress(raw)).decode()
        sys.stdout.write("||GZ:")
        for i in range(0, len(payload), 160):
            sys.stdout.write(payload[i:i+160])
            sys.stdout.write("\n")
        sys.stdout.write("||\n")
    except Exception:
        pass
    sys.stderr.write(tb)
    sys.exit(1)
