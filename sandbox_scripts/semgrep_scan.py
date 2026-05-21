"""Sandbox-side Semgrep pattern-based security scan.

Runs `semgrep scan` *inside* the sandbox with the requested rule
configs, parses the JSON result, caps the findings, and emits them as a
gzip+b64 framed payload on stdout.

Replaces the old host-driven approach where the agent inline-wrote a
runner + a parser script via
`python3 -c "open(...).write(b64decode(b'<STD-B64>'))"` — ACI's
argv->sh -c mangled the `+` chars in standard base64, corrupting the
script so the scan silently returned no findings.

Baked into the image at /opt/helex/scripts/semgrep_scan.py and invoked
directly with a URL-safe-b64 argv token — same transport as
svc_parse / syft_filter / scip_index.

argv[1]: urlsafe-b64( json({"configs": ["p/secrets", "p/owasp-top-ten"],
                            "cap": 200}) )                     [optional]
stdout : ||GZ:<gzip+b64 of {"tool": "semgrep", "findings": [...]}>||
"""

import sys
import os
import json
import time
import base64
import gzip
import subprocess
import traceback

REPO = "/repo"
OUT = "/tmp/semgrep.json"

_DEFAULT_CONFIGS = ["p/secrets", "p/owasp-top-ten"]


def _frame(doc):
    """Emit `doc` as a ||GZ:<gzip+b64>|| frame, b64 split into short lines."""
    payload = base64.b64encode(
        gzip.compress(json.dumps(doc, ensure_ascii=False).encode(),
                      compresslevel=6)
    ).decode()
    sys.stdout.write("||GZ:")
    for i in range(0, len(payload), 160):
        sys.stdout.write(payload[i:i + 160])
        sys.stdout.write("\n")
    sys.stdout.write("||\n")


def _read_snippet(path, start_line, end_line, context=2, max_lines=40):
    """Read the offending lines straight from the cloned repo.

    semgrep redacts `extra.lines` to the literal string "requires login"
    for registry (p/...) rules when run unauthenticated, so it cannot be
    trusted — but the source is right here in the sandbox under /repo.
    A couple of lines of surrounding context are included so both the UI
    and the LLM fix-proposer have something to work with.
    """
    try:
        start_line = int(start_line or 0)
        end_line = int(end_line or start_line)
    except (TypeError, ValueError):
        return ""
    if not path or start_line < 1:
        return ""
    fp = path if path.startswith("/") else os.path.join(REPO, path)
    try:
        with open(fp, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except Exception:
        return ""
    lo = max(0, start_line - 1 - context)
    hi = min(len(lines), max(end_line, start_line) + context)
    snippet = lines[lo:lo + max_lines]
    return "".join(snippet).rstrip("\n")


def main():
    cfg = {}
    if len(sys.argv) >= 2:
        try:
            cfg = json.loads(base64.urlsafe_b64decode(sys.argv[1]).decode())
        except Exception:
            cfg = {}
    configs = cfg.get("configs") or _DEFAULT_CONFIGS
    cap = int(cfg.get("cap") or 200)

    cmd = ["semgrep", "scan"]
    for c in configs:
        cmd.append("--config=" + str(c))
    cmd += [
        REPO,
        "--json",
        "--output", OUT,
        "--quiet",
        "--metrics=off",
        "--no-error",
    ]
    env = dict(os.environ)
    env.update({
        "SEMGREP_SEND_METRICS": "off",
        "SEMGREP_ENABLE_VERSION_CHECK": "0",
        "SEMGREP_FORCE_COLOR": "0",
        "SEMGREP_CI": "1",
    })
    # Run semgrep with a HEARTBEAT. ACI streams this script's stdout over a
    # websocket; semgrep writes its findings to a file and is otherwise
    # silent, so without output the connection idles and Azure reaps it
    # ("WinError 10054"). A periodic newline keeps the websocket warm.
    # semgrep's own stdout is discarded — results go to OUT.
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, env=env)
    deadline = time.time() + 360       # below the host exec timeout (420s)
    timed_out = False
    while True:
        try:
            proc.wait(timeout=15)
            break
        except subprocess.TimeoutExpired:
            if time.time() > deadline:
                proc.kill()
                proc.wait()
                timed_out = True
                break
            sys.stdout.write("\n")     # heartbeat — keep the exec websocket alive
            sys.stdout.flush()

    returncode = proc.returncode
    stderr_bytes = proc.stderr.read() if proc.stderr else b""

    if timed_out:
        _frame({"tool": "semgrep", "findings": [],
                "error": "semgrep_timeout: exceeded 360s"})
        return

    if not os.path.exists(OUT):
        _frame({
            "tool": "semgrep", "findings": [],
            "error": "semgrep_no_output: exit={} stderr={}".format(
                returncode,
                stderr_bytes[:300].decode("utf-8", "ignore")),
        })
        return

    try:
        with open(OUT) as f:
            d = json.load(f)
    except Exception as e:
        _frame({
            "tool": "semgrep", "findings": [],
            "error": "semgrep_unreadable: {}: {}".format(
                type(e).__name__, str(e)[:200]),
        })
        return

    # Canonical finding schema — shared with the security_compliance agent;
    # see backend/shared/finding_classifier.py. Semgrep's ERROR/WARNING/INFO
    # severity is normalized to the standard scale by the classifier.
    findings = []
    for r in (d.get("results") or [])[:cap]:
        extra = r.get("extra", {}) or {}
        start = r.get("start", {}) or {}
        end = r.get("end", {}) or {}
        msg = r.get("message", "") or extra.get("message", "") or ""
        path = r.get("path", "") or ""
        start_line = start.get("line", 0) or 0

        # Real offending code, read from the repo. `extra.lines` is often
        # the redacted "requires login" placeholder — never surface that.
        code = _read_snippet(path, start_line, end.get("line", start_line))
        if not code:
            raw = extra.get("lines", "") or ""
            code = "" if raw.strip().lower() == "requires login" else raw

        findings.append({
            "tool": "semgrep",
            "type": "CODE_PATTERN",
            "rule_id": r.get("check_id", ""),
            "severity": extra.get("severity", r.get("severity", "WARNING")),
            "title": msg[:200],
            "message": msg,
            "file": path[6:] if path.startswith("/repo/") else path,
            "line": start_line,
            "resource": "",
            "version": "",
            "fixed_version": "",
            "code": code,
        })

    # Diagnostics — so the host can tell "semgrep genuinely found nothing"
    # apart from "semgrep scanned nothing / failed to load its rules".
    #
    # semgrep's errors[] mixes two very different things:
    #   * per-file PARSE errors — an individual file it couldn't parse
    #     (e.g. a Nunjucks/Jinja .html template). Benign: that one file is
    #     skipped, the scan is otherwise complete.
    #   * RULE/config errors — a ruleset that failed to load. Real problem:
    #     those rules never ran.
    # They must not be conflated, or a clean scan looks broken.
    paths = d.get("paths") or {}
    scanned = paths.get("scanned")
    parse_errors = 0
    rule_errors = []
    for e in (d.get("errors") or []):
        if isinstance(e, dict):
            etype = str(e.get("type") or "")
            emsg = str(e.get("message") or e.get("long_msg") or e.get("type") or e)
        else:
            etype, emsg = "", str(e)
        blob = (etype + " " + emsg).lower()
        if any(k in blob for k in ("syntax error", "lexical", "parsing",
                                   "partial", "timeout", "out of memory")):
            parse_errors += 1            # benign — file skipped
        else:
            rule_errors.append(emsg[:200])

    _frame({
        "tool": "semgrep",
        "findings": findings,
        "diagnostics": {
            "semgrep_version": d.get("version", ""),
            "returncode": returncode,
            "configs": configs,
            "scanned_files": len(scanned) if isinstance(scanned, list) else None,
            "result_count": len(d.get("results") or []),
            "parse_errors": parse_errors,
            "rule_errors": rule_errors[:10],
            "stderr_tail": stderr_bytes[-600:].decode("utf-8", "ignore"),
        },
    })


try:
    main()
except Exception:
    tb = traceback.format_exc()
    try:
        _frame({"tool": "semgrep", "findings": [], "fatal_error": tb[:4000]})
    except Exception:
        pass
    sys.stderr.write(tb)
    sys.exit(1)
