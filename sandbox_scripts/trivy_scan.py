"""Sandbox-side Trivy filesystem vulnerability scan.

Runs `trivy fs /repo` *inside* the sandbox, parses the JSON result, and
emits a slim findings list as a gzip+b64 framed payload on stdout.

The vuln + java DBs are baked into the sandbox image at build time
(`trivy fs --download-db-only` in Dockerfile.sandbox), so we always run
with `TRIVY_SKIP_UPDATE=true` / `TRIVY_SKIP_JAVA_DB_UPDATE=true` — no
runtime DB download, no GHCR rate-limit roulette, no 280-s wait for a
fresh sandbox.  If the bake didn't land we surface that loudly as a
scanner-warning rather than silently returning [].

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
import time
import traceback

REPO = "/repo"
OUT = "/tmp/trivy.json"

# trivy emits this when --skip-update is set but the vuln DB hasn't been
# pre-baked.  Surface it loudly via scanner_warnings so the run isn't
# silently misleading.
_FIRST_RUN_MSG = b"cannot be specified on the first run"


def _frame(doc):
    """Emit `doc` as a ||GZ:<gzip+b64>|| frame, b64 split into short lines.

    Same transport as svc_parse / scip_index / dep_collect — the
    code_intelligence agent uses this exact pattern reliably.  The agent
    side uses `_decode_framed` which iterates every frame and keeps the
    last valid JSON, so a partial/corrupt frame followed by a valid one
    still recovers.

    The previous file-based transport (write gzip to /tmp, read back via
    a second exec) hit ACI's exec quirks harder than this inline one —
    `python3 -c` with extra argv tokens gets shredded by ACI's
    whitespace-tokeniser, while the baked-script invocation
    (`python3 /opt/helex/scripts/trivy_scan.py <urlsafe-b64>`) is a
    proven 3-token shape that always works.

    Reliability hinges on payload SIZE not transport choice — see the
    truncation in main() that caps message/title length and finding
    count to keep the gzipped JSON well under the WS sweet spot.
    """
    payload = base64.b64encode(
        gzip.compress(json.dumps(doc, ensure_ascii=False).encode(),
                      compresslevel=6)
    ).decode()
    sys.stdout.write("||GZ:")
    for i in range(0, len(payload), 160):
        sys.stdout.write(payload[i:i + 160])
        sys.stdout.write("\n")
    sys.stdout.write("||\n")
    sys.stdout.flush()


def _run_trivy(severity):
    """Run trivy.  DB updates disabled — we expect the image to ship a
    pre-warmed vuln + java DB.  Returns (CompletedProcess, duration_s)."""
    cmd = [
        "trivy", "fs", REPO,
        "--format", "json",
        "--severity", severity,
        "--quiet",
        "-o", OUT,
    ]
    env = dict(os.environ)
    env["TRIVY_DISABLE_VEX_NOTICE"]    = "1"
    env["TRIVY_SKIP_UPDATE"]           = "true"
    env["TRIVY_SKIP_JAVA_DB_UPDATE"]   = "true"
    t0 = time.monotonic()
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       env=env, timeout=180)
    return p, round(time.monotonic() - t0, 2)


def main():
    cfg = {}
    if len(sys.argv) >= 2:
        try:
            cfg = json.loads(base64.urlsafe_b64decode(sys.argv[1]).decode())
        except Exception:
            cfg = {}
    severity = cfg.get("severity") or "HIGH,CRITICAL"

    p, duration = _run_trivy(severity)

    combined_stderr = (p.stderr or b"")[:1500].decode("utf-8", "ignore")

    # Pre-baked DB missing — we explicitly DO NOT fall back to a runtime
    # download here.  Image builds should fail or warn instead.
    if _FIRST_RUN_MSG in (p.stdout or b"") + (p.stderr or b""):
        _frame({
            "tool": "trivy", "findings": [],
            "error": (
                "trivy_no_db: vulnerability DB not pre-baked in the sandbox "
                "image (TRIVY_SKIP_UPDATE was rejected). Rebuild the image "
                "with `trivy fs --download-db-only` so this scan can run "
                "offline.  Skipping vuln scan for this run."
            ),
            "diagnostics": {
                "exit": p.returncode,
                "duration_s": duration,
                "stderr_tail": combined_stderr,
            },
        })
        return

    if not os.path.exists(OUT):
        _frame({
            "tool": "trivy", "findings": [],
            "error": "trivy_no_output: exit={} duration_s={} stderr={}".format(
                p.returncode, duration, combined_stderr[:300],
            ),
            "diagnostics": {
                "exit": p.returncode,
                "duration_s": duration,
                "stderr_tail": combined_stderr,
            },
        })
        return

    try:
        with open(OUT) as f:
            d = json.load(f)
    except Exception as e:
        _frame({
            "tool": "trivy", "findings": [],
            "error": "trivy_unreadable: {}: {}".format(
                type(e).__name__, str(e)[:200],
            ),
            "diagnostics": {"exit": p.returncode, "duration_s": duration},
        })
        return

    # Canonical finding schema — shared with the security_compliance agent;
    # see backend/shared/finding_classifier.py. `fixed_version` is what makes
    # a CVE fixable (dependency bump) vs unfixable (no patch published).
    #
    # SIZE CONTROLS — the inline gzip+b64 transport (same one svc_parse
    # uses successfully) becomes unreliable on ACI's exec WS above ~15 KB
    # of gzip output.  Trivy's per-CVE Description text is the dominant
    # cost: a single CVE can carry a 1-2 KB paragraph, so 30 findings
    # easily overflow the sweet spot.  We:
    #   * cap each `message` (Description) to MSG_CAP chars
    #   * cap `title` to TITLE_CAP chars
    #   * cap total findings to FINDING_CAP, severity-prioritised
    # The severity counts stay TRUE in `diagnostics.severity_breakdown`
    # so the dashboard can still report "X findings (Y shown)".
    MSG_CAP = 240
    TITLE_CAP = 160
    FINDING_CAP = 150
    _SEV_RANK = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3, "UNKNOWN": 4}
    findings_all = []
    severity_breakdown = {"CRITICAL": 0, "HIGH": 0, "MEDIUM": 0, "LOW": 0, "UNKNOWN": 0}
    for result in (d.get("Results") or []):
        target = result.get("Target", "")
        for vuln in (result.get("Vulnerabilities") or []):
            sev = vuln.get("Severity", "UNKNOWN")
            severity_breakdown[sev] = severity_breakdown.get(sev, 0) + 1
            findings_all.append({
                "tool": "trivy",
                "type": "CVE",
                "rule_id": vuln.get("VulnerabilityID", ""),
                "severity": sev,
                "title": (vuln.get("Title", "") or vuln.get("VulnerabilityID", ""))[:TITLE_CAP],
                "message": (vuln.get("Description", "") or vuln.get("Title", ""))[:MSG_CAP],
                "file": target,
                "line": 0,
                "resource": vuln.get("PkgName", ""),
                "version": vuln.get("InstalledVersion", ""),
                "fixed_version": vuln.get("FixedVersion", ""),
                "code": "",
            })
    # Severity-prioritise then cap, so CRITICAL/HIGH always survive
    # truncation even on noisy npm trees with hundreds of MEDIUM/LOW.
    findings_all.sort(key=lambda f: _SEV_RANK.get(f["severity"], 9))
    findings = findings_all[:FINDING_CAP]
    truncated = len(findings_all) - len(findings)

    # Always emit per-run diagnostics so a "0 findings" outcome is
    # explainable: did trivy scan any targets at all?  How long did it
    # take?  Did it report any non-fatal errors via stderr?
    diagnostics = {
        "exit":          p.returncode,
        "duration_s":    duration,
        "target_count":  len(d.get("Results") or []),
        "severity_breakdown": severity_breakdown,   # TRUE counts, pre-cap
        "findings_returned": len(findings),
        "findings_truncated": truncated,
    }
    if combined_stderr.strip():
        diagnostics["stderr_tail"] = combined_stderr[:500]

    _frame({"tool": "trivy", "findings": findings, "diagnostics": diagnostics})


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
