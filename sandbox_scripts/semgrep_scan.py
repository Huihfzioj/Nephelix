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
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       env=env, timeout=240)

    if not os.path.exists(OUT):
        _frame({
            "tool": "semgrep", "findings": [],
            "error": "semgrep_no_output: exit={} stderr={}".format(
                p.returncode,
                (p.stderr or b"")[:300].decode("utf-8", "ignore")),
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

    findings = []
    for r in (d.get("results") or [])[:cap]:
        extra = r.get("extra", {}) or {}
        start = r.get("start", {}) or {}
        msg = r.get("message", "") or extra.get("message", "") or ""
        findings.append({
            "tool": "semgrep",
            "type": "CODE_PATTERN",
            "id": r.get("check_id", ""),
            "title": msg[:200],
            "severity": extra.get("severity", r.get("severity", "WARNING")),
            "description": msg,
            "file": r.get("path", ""),
            "line": start.get("line", 0),
            "code": extra.get("lines", ""),
        })

    _frame({"tool": "semgrep", "findings": findings})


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
