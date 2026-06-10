"""Unit tests for the iac_generator security-remediation prompt + scaffolding
helpers (the pure pieces — no LLM / terraform is invoked)."""
from backend.orchestrator.agents.iac_generator import agent as ig
from backend.shared.schemas.pipeline_state import PipelineConfig


def test_security_fix_prompt_includes_tf_findings_and_guidance():
    p = ig.build_security_fix_prompt(
        'resource "azurerm_container_registry" "acr" { sku = "Basic" }',
        [{
            "rule_id": "CKV_AZURE_165", "title": "Ensure TLS", "severity": "MEDIUM",
            "file": "main.tf", "line": 10, "resource": "azurerm_container_registry.acr",
            "guideline": "https://docs.example.com/165",
        }],
    )
    assert "## Current main.tf" in p
    assert "azurerm_container_registry" in p          # the current TF is included
    assert "CKV_AZURE_165" in p
    assert "Ensure TLS" in p
    assert "main.tf:10" in p                          # location
    assert "https://docs.example.com/165" in p        # remediation guidance
    assert "corrected main.tf" in p.lower()


def test_security_fix_system_prompt_is_targeted():
    s = ig.SECURITY_FIX_SYSTEM_PROMPT
    assert "Output ONLY" in s
    assert "Resolve EVERY finding" in s


def test_azure_variables_include_swa_region():
    # The Static Web Apps region must be a separate variable (SWA is only in a
    # subset of regions), defaulting to a supported one.
    v = ig._variables_tf("azure", PipelineConfig())
    assert 'variable "swa_region"' in v
    assert 'default     = "westeurope"' in v


def test_default_region_azure_is_swedencentral():
    assert ig._DEFAULT_REGION["azure"] == "swedencentral"
