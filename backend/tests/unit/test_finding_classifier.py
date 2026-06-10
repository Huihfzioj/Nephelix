"""Unit tests for the shared finding classifier — the checkov/OPA misconfig
branch maps `guideline` → `fix_guidance` and marks them fixable, and the
compliance gate fails only on UNFIXABLE high/critical."""
from backend.shared.finding_classifier import (
    classify_finding, build_audit_report, severity_rank,
)


def test_checkov_misconfig_is_fixable_with_guideline():
    c = classify_finding({
        "tool": "checkov", "type": "MISCONFIG", "rule_id": "CKV_AZURE_165",
        "guideline": "https://docs.example.com/azr-165",
    })
    assert c["fixable"] is True
    assert c["fix_guidance"] == "https://docs.example.com/azr-165"


def test_misconfig_without_guideline_gets_default_guidance():
    c = classify_finding({"tool": "checkov", "type": "MISCONFIG", "rule_id": "X"})
    assert c["fixable"] is True
    assert c["fix_guidance"]              # non-empty fallback text


def test_severity_rank_order():
    assert severity_rank("CRITICAL") > severity_rank("HIGH") > severity_rank("MEDIUM")


def test_compliance_passes_with_only_fixable_findings():
    # 58 fixable misconfigs, none unfixable → compliance passes (they're surfaced
    # + drive remediation, they don't block).
    findings = [{"tool": "checkov", "type": "MISCONFIG", "rule_id": f"C{i}",
                 "severity": "MEDIUM"} for i in range(5)]
    report = build_audit_report(findings)
    assert report.compliance_passed is True
    assert len(report.fixable_findings) == 5
    assert report.unfixable_findings == []


def test_compliance_fails_on_unfixable_high():
    # A CVE with no fixed version is unfixable; HIGH severity → blocks.
    findings = [{
        "tool": "trivy", "type": "CVE", "rule_id": "CVE-1", "severity": "HIGH",
        "fixed_version": "",
    }]
    report = build_audit_report(findings)
    assert report.compliance_passed is False
