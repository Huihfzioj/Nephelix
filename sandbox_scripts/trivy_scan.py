"""Sandbox-side Trivy filesystem vulnerability scan.

Runs `trivy fs /repo` *inside* the sandbox, parses the JSON result, and
emits a slim findings list as a gzip+b64 framed payload on stdout.

Replaces the old host-driven approach where the agent inline-wrote a
runner + a parser script via
`python3 -c "open(...).write(b64decode(b'<STD-B64>'))"`.  ACI joins argv
with spaces and runs it through /bin/sh -c, so the `+` chars in standard
base64 were URL-decoded to spaces, corrupting the script — it then
crashed (empty output) or emitted truncated JSON, and the scan silently
returned no findings.

Baked into the image at /opt/helex/scripts/trivy_scan.py and invoked
directly with a URL-safe-b64 argv token — same transport as
svc_parse / syft_filter / scip_index.

argv[1]: urlsafe-b64( json({"severity": "HIGH,CRITICAL"}) )   [optional]
stdout : ||GZ:<gzip+b64 of {"tool": "trivy", "findings": [...]}>||
"""

import sys
import os
import json
import base64
import gzip
import subprocess
import traceback

REPO = "/repo"
OUT = "/tmp/trivy.json"

# trivy prints this when --skip-update is set but the vuln DB has not
# been downloaded into the sandbox yet (always true on a fresh sandbox).
_FIRST_RUN_MSG = b"cannot be specified on the first run"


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


def _run_trivy(severity):
    """Run trivy, writing JSON to OUT. Retries without TRIVY_SKIP_UPDATE
    when the vuln DB has not been cached yet."""
    cmd = [
        "trivy", "fs", REPO,
        "--format", "json",
        "--severity", severity,
        "--quiet",
        "-o", OUT,
    ]
    env = dict(os.environ)
    env["TRIVY_DISABLE_VEX_NOTICE"] = "1"
    env["TRIVY_SKIP_UPDATE"] = "true"
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       env=env, timeout=150)

    combined = (p.stdout or b"") + (p.stderr or b"")
    if _FIRST_RUN_MSG in combined:
        # First scan on this sandbox — let trivy download its vuln DB.
        env.pop("TRIVY_SKIP_UPDATE", None)
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           env=env, timeout=280)
    return p


def main():
    cfg = {}
    if len(sys.argv) >= 2:
        try:
            cfg = json.loads(base64.urlsafe_b64decode(sys.argv[1]).decode())
        except Exception:
            cfg = {}
    severity = cfg.get("severity") or "HIGH,CRITICAL"

    p = _run_trivy(severity)

    if not os.path.exists(OUT):
        _frame({
            "tool": "trivy", "findings": [],
            "error": "trivy_no_output: exit={} stderr={}".format(
                p.returncode,
                (p.stderr or b"")[:300].decode("utf-8", "ignore")),
        })
        return

    try:
        with open(OUT) as f:
            d = json.load(f)
    except Exception as e:
        _frame({
            "tool": "trivy", "findings": [],
            "error": "trivy_unreadable: {}: {}".format(
                type(e).__name__, str(e)[:200]),
        })
        return

    # Canonical finding schema — shared with the security_compliance agent;
    # see backend/shared/finding_classifier.py. `fixed_version` is what makes
    # a CVE fixable (dependency bump) vs unfixable (no patch published).
    findings = []
    for result in (d.get("Results") or []):
        target = result.get("Target", "")
        for vuln in (result.get("Vulnerabilities") or []):
            findings.append({
                "tool": "trivy",
                "type": "CVE",
                "rule_id": vuln.get("VulnerabilityID", ""),
                "severity": vuln.get("Severity", "UNKNOWN"),
                "title": vuln.get("Title", "") or vuln.get("VulnerabilityID", ""),
                "message": vuln.get("Description", "") or vuln.get("Title", ""),
                "file": target,
                "line": 0,
                "resource": vuln.get("PkgName", ""),
                "version": vuln.get("InstalledVersion", ""),
                "fixed_version": vuln.get("FixedVersion", ""),
                "code": "",
            })

    _frame({"tool": "trivy", "findings": findings})


try:
    main()
except Exception:
    tb = traceback.format_exc()
    try:
        _frame({"tool": "trivy", "findings": [], "fatal_error": tb[:4000]})
    except Exception:
        pass
    sys.stderr.write(tb)
    sys.exit(1)
