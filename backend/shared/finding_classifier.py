"""Shared security-finding classifier.

ONE categorization, used identically by both:
  * source_security_scan agent  — scans the repo source (Trivy fs CVEs,
    Semgrep code patterns, optional Joern).
  * security_compliance agent   — scans the generated IaC (Checkov,
    Trivy config, OPA policies).

It is fully deterministic and rule-based — no LLM — so the two agents
always agree, results are reproducible, and the standalone scan endpoint
has no dependency on a local model server.

── Canonical finding schema ──────────────────────────────────────────────
Every finding both agents emit, BEFORE classification:

    tool          : str  - trivy | semgrep | checkov | opa | joern
    type          : str  - CVE | MISCONFIG | CODE_PATTERN | POLICY | …
    rule_id       : str  - CVE-…, GHSA-…, CKV…, semgrep check_id, AVD-…
    severity      : str  - any case; normalized here to
                           CRITICAL | HIGH | MEDIUM | LOW | UNKNOWN
    title         : str  - short human-readable summary
    message       : str  - longer description
    file          : str  - path
    line          : int  - line number (0 if n/a)
    resource      : str  - package name / k8s or TF resource / ''
    version       : str  - installed version (CVEs), else ''
    fixed_version : str  - patched version if one exists (CVEs), else ''
    code          : str  - offending snippet (semgrep/joern), else ''
    guideline     : str  - tool-supplied remediation hint, else ''

classify_finding() then adds:

    fixable                     : bool
    fix_type                    : str
    fix_difficulty              : str  - easy | medium | hard
    requires_human_intervention : bool
    fix_guidance                : str
"""

from backend.shared.schemas.pipeline_state import AuditReport

# Standard severity scale shared by every tool.
_SEVERITY_RANK = {"CRITICAL": 4, "HIGH": 3, "MEDIUM": 2, "LOW": 1, "UNKNOWN": 0}

# Semgrep reports ERROR/WARNING/INFO — map onto the standard scale.
_SEMGREP_SEVERITY = {"ERROR": "HIGH", "WARNING": "MEDIUM", "INFO": "LOW"}

# A rule id with one of these prefixes is a published vulnerability, not a
# misconfiguration — its fixability depends on whether a patch exists.
_CVE_PREFIXES = ("CVE-", "GHSA-")


def severity_rank(sev: str) -> int:
    """Numeric rank for a severity string (CRITICAL=4 … UNKNOWN=0)."""
    return _SEVERITY_RANK.get((sev or "UNKNOWN").upper(), 0)


def normalize_severity(sev: str) -> str:
    """Coerce any tool's severity string onto the standard scale."""
    s = (sev or "").strip().upper()
    if s in _SEVERITY_RANK:
        return s
    if s in _SEMGREP_SEVERITY:          # ERROR / WARNING / INFO
        return _SEMGREP_SEVERITY[s]
    return "UNKNOWN"


def classify_finding(finding: dict) -> dict:
    """Deterministic fixable/unfixable verdict for ONE finding.

    Rules (evidence-based):
      * CVE / GHSA WITH a known fixed version  -> fixable (bump the dep)
      * CVE / GHSA with NO fixed version       -> unfixable (upstream patch)
      * hardcoded secret (semgrep secrets)     -> fixable, needs a human
      * misconfiguration (checkov / opa / trivy config) -> fixable (config)
      * any other code pattern                 -> fixable (code change)
    """
    rule_u = str(finding.get("rule_id") or "").strip().upper()
    tool = str(finding.get("tool") or "").lower()
    ftype = str(finding.get("type") or "").upper()

    # ── Published vulnerability (CVE / GHSA) ──────────────────────────────
    if rule_u.startswith(_CVE_PREFIXES):
        fixed = str(finding.get("fixed_version") or "").strip()
        pkg = str(finding.get("resource") or "").strip()
        if fixed:
            return {
                "fixable": True,
                "fix_type": "dependency_upgrade",
                "fix_difficulty": "easy",
                "requires_human_intervention": False,
                "fix_guidance": (
                    f"Upgrade {pkg or 'the affected package'} to "
                    f"{fixed} or later."
                ),
            }
        return {
            "fixable": False,
            "fix_type": "upstream_patch",
            "fix_difficulty": "hard",
            "requires_human_intervention": True,
            "fix_guidance": (
                "No patched version is published yet. Track the advisory, "
                "apply a mitigation, or replace the dependency."
            ),
        }

    # ── Hardcoded secret ──────────────────────────────────────────────────
    if tool == "semgrep" and "secret" in rule_u.lower():
        return {
            "fixable": True,
            "fix_type": "secret_rotation",
            "fix_difficulty": "medium",
            "requires_human_intervention": True,
            "fix_guidance": (
                "Remove the hardcoded secret, rotate it, and load it from a "
                "secret manager or environment variable."
            ),
        }

    # ── Misconfiguration (IaC) ────────────────────────────────────────────
    if tool in ("checkov", "opa") or ftype in ("MISCONFIG", "POLICY"):
        return {
            "fixable": True,
            "fix_type": "configuration_change",
            "fix_difficulty": "easy",
            "requires_human_intervention": False,
            "fix_guidance": (
                str(finding.get("guideline") or "")
                or "Adjust the IaC configuration to satisfy the policy."
            ),
        }

    # ── Generic code pattern (semgrep non-secret, joern, …) ───────────────
    return {
        "fixable": True,
        "fix_type": "code_change",
        "fix_difficulty": "medium",
        # A proven taint flow needs a human to confirm the data path.
        "requires_human_intervention": ftype == "TAINT_FLOW",
        "fix_guidance": (
            str(finding.get("guideline") or "")
            or "Review the flagged code and apply the recommended fix."
        ),
    }


def classify_all(findings: list[dict]) -> list[dict]:
    """Return a new list: every finding with its severity normalized and
    the classification fields merged in."""
    out: list[dict] = []
    for f in findings:
        c = dict(f)
        c["severity"] = normalize_severity(c.get("severity"))
        c.update(classify_finding(c))
        out.append(c)
    return out


def build_audit_report(findings: list[dict], *, exhausted: bool = False) -> AuditReport:
    """Build a uniform AuditReport from raw findings.

    Used by BOTH the source_security_scan and security_compliance agents so
    that categorization, counts, and the compliance gate are identical.

    Compliance gate: a run fails only when it has an UNFIXABLE finding of
    HIGH or CRITICAL severity. Fixable findings never fail the gate — they
    are surfaced for the user / trigger IaC regeneration. A low-severity
    unfixable finding is reported but is not a blocker.
    """
    classified = classify_all(findings)

    fixable = [f for f in classified if f.get("fixable")]
    unfixable = [f for f in classified if not f.get("fixable")]

    critical_count = sum(1 for f in classified if f["severity"] == "CRITICAL")
    high_count = sum(1 for f in classified if f["severity"] == "HIGH")

    blocking = [
        f for f in unfixable
        if severity_rank(f["severity"]) >= severity_rank("HIGH")
    ]
    compliance_passed = len(blocking) == 0

    return AuditReport(
        findings=classified,
        compliance_passed=compliance_passed,
        critical_count=critical_count,
        high_count=high_count,
        fixable_findings=fixable,
        unfixable_findings=unfixable,
        common_findings=[],
        exhausted=exhausted,
    )
