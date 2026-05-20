"""Sandbox-side storage finder (Phase 6C Tier 2).

Runs semgrep with the pre-installed storage rule set in
`/opt/helex/semgrep_rules/storage/` over each service path and returns
the raw findings as gzip+base64 framed JSON (same transport / structure
as route_finder / edge_finder).

Per finding:
    {
      "rule_id": "helex-storage-py-sqlalchemy",
      "kind":    "storage",
      "subtype": "sqlite" | "embedded" | "upload",
      "path":    "sqlite:///./data/app.db"   (raw $PATH, NOT cleaned),
      "file":    "app/db.py",
      "line":    12,
      "snippet": "engine = create_engine(\"sqlite:///./data/app.db\")",
    }

Path-string cleanup (strip sqlite:/// / file: schemes, resolve to the
mount directory) and StorageSpec mapping live host-side in
`storage_resolver.py` — keeps this script dumb and the heuristics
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
RULES_DIR = "/opt/helex/semgrep_rules/storage/"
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

# First string literal in a line: "...", '...', `...`, optional prefix.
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
    """Read the matched source span from disk (storage_finder runs in
    the sandbox where /repo files exist).  semgrep reliably reports
    file + line even on builds whose JSON omits metavars."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError:
        return ""
    s = max(0, (start_line or 1) - 1)
    e = min(len(lines), max(s + 1, (end_line or start_line or 1)))
    e = min(e, s + 3)
    return " ".join(ln.strip() for ln in lines[s:e])


def _derive_path(text):
    """First string literal that looks like a path or file-DB URL."""
    for _q, val in _STR_RE.findall(text or ""):
        v = val.strip()
        if not v or any(c.isspace() for c in v):
            continue
        low = v.lower()
        if (low.startswith(("sqlite:", "file:", "jdbc:"))
                or v.startswith(("/", "./", "../", "~"))
                or "/" in v
                or _re.search(r"\.(db|sqlite3?|duckdb|s3db)$", low)):
            return v
    return ""


def _extract_findings(doc):
    out = []
    for r in (doc.get("results") or []):
        rule_id = r.get("check_id") or ""
        hx = rule_id.find("helex-storage-")
        if hx != -1:
            rule_id = rule_id[hx:]
        extra = r.get("extra") or {}
        meta = extra.get("metadata") or {}
        mvars = extra.get("metavars") or {}

        path = _mv(mvars, "$PATH", "$URL")
        snippet = extra.get("lines") or ""
        fpath = r.get("path") or ""
        sline = (r.get("start") or {}).get("line", 0)
        eline = (r.get("end") or {}).get("line", sline)

        # Robust fallback: this semgrep build does NOT populate metavars,
        # and `extra.lines` can be misleading — always read the real
        # source by line number (semgrep's start.line IS correct).
        if not path:
            src = _read_src_lines(fpath, sline, eline)
            if not src:
                src = snippet
            path = _derive_path(src)

        out.append({
            "rule_id": rule_id,
            "kind":    meta.get("helex_kind") or "storage",
            "subtype": meta.get("helex_subtype") or "",
            "path":    (path or "")[:400],
            "file":    fpath,
            "line":    sline,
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
