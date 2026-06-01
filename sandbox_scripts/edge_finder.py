"""Sandbox-side edge finder (Phase 4).

Runs semgrep with the pre-installed helex rule set in
`/opt/helex/semgrep_rules/edges/` over each service path and returns the
raw findings as gzip+base64 framed JSON (same transport as scip_index).

Output structure:
    {
      "rules_ok":    bool,            # semgrep ran successfully at least once
      "rule_errors": [str, ...],
      "services": {
        "<service_path>": {
          "findings": [
            {
              "rule_id":  "helex-edge-http-python-requests",
              "protocol": "http",
              "lib":      "requests",
              "direction": "publish|subscribe|any",  # for messaging only
              "file":     "app/api/client.py",
              "line":     42,
              "url_metavar": "URL",      # which metavariable holds the target
              "url_value":   "...",      # raw text matched (literal or env-var expr)
              "topic_value": "...",      # for messaging rules only
              "snippet":  "requests.get(USER_URL)",
            },
            ...
          ],
          "files_scanned": int,
          "duration_ms":   int,
          "error":         null,
        }
      }
    }

The host-side resolver in `agent.py` then converts each finding to either:
  * a `ServiceEdge(from=service, to=resolved_target, protocol, ...)`, OR
  * an entry in the separate `messaging_topology` field if pub/sub.

Resolution heuristics live host-side, NOT here — keeps this script
dumb and the URL/env-var → service mapping iterable without rebuilds.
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
RULES_DIR = "/opt/helex/semgrep_rules/edges/"
SEMGREP_TIMEOUT = 300  # per service


def _run_semgrep(target_dir):
    """Run semgrep with our edge rules.  Returns (parsed_dict, error)."""
    t0 = time.time()
    try:
        # IMPORTANT: exclude the dep-install dirs created by scip_index.py
        # (`.scip_pyenv`, `node_modules`, `.go/pkg`, etc.).  Otherwise semgrep
        # happily matches the gRPC / requests / express library source itself
        # — e.g. `def secure_channel(target, ...)` inside the installed grpc
        # package matches our `grpc.secure_channel($TARGET)` rule, polluting
        # findings with library code that has nothing to do with the service
        # actually calling out to another service.  Also skip common build
        # artefact dirs that shouldn't carry app-level edges.
        _excludes = [
            ".scip_pyenv", "node_modules", ".npm", "vendor",
            ".go", ".gradle", ".m2", "target", "build", "dist",
            "__pycache__", ".venv", "venv", ".tox",
            "test", "tests", "__tests__", "testdata",
        ]
        _excl_args = []
        for _e in _excludes:
            _excl_args.extend(["--exclude", _e])
        r = subprocess.run(
            [
                "semgrep", "--config", RULES_DIR,
                "--json", "--quiet",
                "--no-git-ignore",
                "--metrics", "off",
                "--disable-version-check",
                *_excl_args,
                target_dir,
            ],
            capture_output=True, timeout=SEMGREP_TIMEOUT, check=False,
        )
        ms = int((time.time() - t0) * 1000)
        if not r.stdout:
            err = (r.stderr or b"").decode("utf-8", errors="replace")[:400]
            return None, "no stdout (exit {}): {}".format(r.returncode, err), ms
        try:
            doc = json.loads(r.stdout)
        except Exception as e:
            return None, "json parse: {}".format(e), ms
        return doc, None, ms
    except subprocess.TimeoutExpired:
        return None, "timeout after {}s".format(SEMGREP_TIMEOUT), \
               int((time.time() - t0) * 1000)


def _extract_findings(semgrep_doc):
    """Reduce semgrep's verbose result format to the small list of facts we
    need downstream.  Each finding is the union of: rule metadata + matched
    text + relevant metavariable values."""
    import re as _re
    out = []
    for r in (semgrep_doc.get("results") or []):
        rule_id = r.get("check_id") or ""
        # semgrep prefixes check_id with the rules-file path components when
        # --config points at a directory, e.g.
        #   "opt.helex.semgrep_rules.edges.http.helex-edge-http-js-fetch"
        # Our rule IDs contain hyphens, not dots, and always start with
        # "helex-edge-".  Recover the canonical id by slicing from there.
        _hx = rule_id.find("helex-edge-")
        if _hx != -1:
            rule_id = rule_id[_hx:]
        meta = (r.get("extra") or {}).get("metadata") or {}
        protocol = meta.get("helex_protocol") or "unknown"
        lib = meta.get("helex_lib") or ""
        direction = meta.get("helex_direction") or ""

        extra = r.get("extra") or {}
        mvars = extra.get("metavars") or {}
        target_metavar = None
        target_value = ""
        for key in ("$URL", "$TARGET", "$TOPIC", "$HOST"):
            if key not in mvars:
                continue
            mv = mvars[key] or {}
            target_metavar = key.lstrip("$")
            # semgrep version drift: the bound value has lived under
            # several keys.  Check each in priority order.
            tv = mv.get("abstract_content") or ""
            if not tv:
                pv = mv.get("propagated_value")
                if isinstance(pv, dict):
                    tv = pv.get("svalue_abstract_content") or ""
                elif isinstance(pv, str):
                    tv = pv
            if not tv:
                tv = mv.get("content") or ""
            target_value = tv
            if target_value:
                break

        snippet = extra.get("lines") or ""

        # WORKAROUND for semgrep's `requires login` placeholder.  When
        # semgrep runs unauthenticated, registry-rule output replaces
        # the matched line text with the literal string "requires login"
        # for the `extra.lines` field — observed for ALL findings in
        # microservices-demo (sample: ['requires login', ...] dumped by
        # the host's Shape M diagnostic).  Without the real source text:
        #   * `url_value` salvage below can't find a quoted URL or
        #     env-var pattern.
        #   * Downstream host-side resolvers (edge_resolver,
        #     Shape M snippet→identifier) have nothing to match against.
        # Same fix the trivy/semgrep scan already applies via its own
        # `_read_snippet` helper — read the lines straight from /repo.
        if snippet.strip().lower() == "requires login" or not snippet:
            _file = r.get("path") or ""
            _start = (r.get("start") or {}).get("line", 0) or 0
            _end   = (r.get("end")   or {}).get("line", _start) or _start
            if _file and _start > 0:
                _fp = _file if _file.startswith("/") else os.path.join("/repo", _file)
                try:
                    with open(_fp, "r", encoding="utf-8",
                              errors="replace") as _fh:
                        _lines = _fh.readlines()
                    _lo = max(0, _start - 1)
                    _hi = min(len(_lines), max(_end, _start) + 1)
                    snippet = "".join(_lines[_lo:_hi]).rstrip("\n")
                except Exception:
                    snippet = ""

        # Fallback: if no metavar value resolved, salvage a target token
        # from the matched source line — a quoted URL/host or an env-var
        # reference.  This rescues findings on semgrep builds whose JSON
        # doesn't populate metavars the way we expect.
        if not target_value and snippet:
            m = _re.search(
                r"""['"`]([a-zA-Z][\w.\-]*://[^'"`]+|[a-zA-Z][\w.\-]+:\d{2,5}[^'"`]*)['"`]""",
                snippet,
            )
            if not m:
                m = _re.search(
                    r"""(?:os\.g?etenv|os\.environ(?:\.get)?|process\.env\.?|"""
                    r"""import\.meta\.env\.?)[\[\(.]?\s*['"]?([A-Z_][A-Z0-9_]*)""",
                    snippet,
                )
            if m:
                target_value = m.group(1)
                target_metavar = target_metavar or "salvaged"

        out.append({
            "rule_id":      rule_id,
            "protocol":     protocol,
            "lib":          lib,
            "direction":    direction,
            "file":         r.get("path") or "",
            "line":         (r.get("start") or {}).get("line", 0),
            "url_metavar":  target_metavar,
            "url_value":    target_value[:400],
            "snippet":      snippet[:300],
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
        result = _run_semgrep(full)
        if isinstance(result, tuple) and len(result) == 3:
            doc, err, ms = result
        else:
            doc, err, ms = None, "unexpected runner result", 0
        if doc is None:
            out["services"][key] = {
                "error": err, "findings": [], "files_scanned": 0,
                "duration_ms": ms,
            }
            continue
        findings = _extract_findings(doc)
        scanned = len((doc.get("paths") or {}).get("scanned") or [])
        out["services"][key] = {
            "error":         None,
            "findings":      findings,
            "files_scanned": scanned,
            "duration_ms":   ms,
        }

    # Frame + gzip + base64 — same transport as scip_index.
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
    err_doc = {"rules_ok": False, "rule_errors": [],
               "services": {}, "fatal_error": tb[:4000]}
    try:
        raw = json.dumps(err_doc, ensure_ascii=False).encode()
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
