"""Unit tests for checkov finding extraction + OPA policy-dir lookup.

Guards the regression where findings showed only the bare rule id (the parser
read the wrong JSON keys) and where the built-in OPA policy dir was never found.
"""
from backend.orchestrator.agents.security_compliance.agent import (
    SecurityAndComplianceAgent,
)


def _agent():
    # Skip __init__ (it probes checkov/opa binaries we don't need here).
    return SecurityAndComplianceAgent.__new__(SecurityAndComplianceAgent)


def _checkov_data(**over):
    check = {
        "check_id": "CKV_AZURE_165",
        "check_name": "Ensure the registry uses a current TLS version",
        "check_result": {"result": "FAILED"},
        "file_abs_path": "/tmp/x/main.tf",
        "file_path": "/main.tf",
        "file_line_range": [10, 18],
        "resource": "azurerm_container_registry.acr",
        "severity": "MEDIUM",
        "guideline": "https://docs.example.com/azr-165",
        "code_block": [[10, 'resource "azurerm_container_registry" "acr" {'],
                       [11, '  sku = "Basic"']],
    }
    check.update(over)
    return {"results": {"failed_checks": [check]}}


def test_extracts_description_line_guideline_and_code():
    f = _agent().extract_checkov_failures(_checkov_data(), "/tmp/x")[0]
    assert f["rule_id"] == "CKV_AZURE_165"
    # title/message come from check_name (not the literal "FAILED" result).
    assert f["title"] == "Ensure the registry uses a current TLS version"
    assert f["message"] == "Ensure the registry uses a current TLS version"
    assert f["line"] == 10                       # from file_line_range, not hardcoded 0
    assert f["file"] == "main.tf"                 # relative to tmp_dir
    assert f["guideline"] == "https://docs.example.com/azr-165"
    assert 'azurerm_container_registry' in f["code"]
    assert f["severity"] == "MEDIUM"
    assert f["tool"] == "checkov"


def test_missing_check_name_falls_back_to_rule_id():
    f = _agent().extract_checkov_failures(_checkov_data(check_name=""), "/tmp/x")[0]
    assert f["title"] == "CKV_AZURE_165"


def test_no_line_range_yields_zero():
    f = _agent().extract_checkov_failures(_checkov_data(file_line_range=[]), "/tmp/x")[0]
    assert f["line"] == 0


def test_no_failed_checks_is_empty():
    assert _agent().extract_checkov_failures({"results": {"failed_checks": []}}, "/tmp") == []


def test_get_policy_dir_finds_existing_standard():
    # The real policies live at policies/standard/ — the old lookup only checked
    # <provider>/standard and global/standard (neither exists) → returned None.
    d = _agent().get_policy_dir("azure")
    assert d is not None
    assert d.replace("\\", "/").endswith("policies/standard")
