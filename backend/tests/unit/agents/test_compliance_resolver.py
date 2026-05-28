"""Unit tests for Phase 2 / Track J — Compliance Signals Resolver."""
import re

from backend.orchestrator.agents.code_intelligence.compliance_resolver import (
    ComplianceHit, scan_text, scan_grep_lines, resolve,
    build_grep_megapattern,
)


# ── PII detection ──────────────────────────────────────────────────────────

def test_pii_python_pydantic_field():
    hits = scan_text(
        "    ssn: str = Field(...)", "model.py",
    )
    assert any(h.bucket == "pii" and h.detail == "ssn" for h in hits)


def test_pii_sqlalchemy_column():
    hits = scan_text(
        "    social_security_number = Column(String(11), nullable=False)",
        "model.py",
    )
    assert any(h.bucket == "pii" and h.detail == "ssn" for h in hits)


def test_pii_typescript_interface():
    hits = scan_text("  passportNumber?: string;", "user.d.ts")
    assert any(h.bucket == "pii" and h.detail == "passport_number" for h in hits)


def test_pii_json_schema_property():
    hits = scan_text('  "creditCardNumber": { "type": "string" }', "schema.json")
    assert any(h.bucket == "pii" and h.detail == "credit_card_number" for h in hits)


def test_pii_sql_column():
    hits = scan_text("    ssn VARCHAR(11) NOT NULL,", "schema.sql")
    assert any(h.bucket == "pii" and h.detail == "ssn" for h in hits)


def test_pii_protobuf_field():
    hits = scan_text("  string drivers_license = 5;", "user.proto")
    assert any(h.bucket == "pii" and h.detail == "drivers_license" for h in hits)


def test_pii_canonicalises_spelling_variants():
    hits1 = scan_text("dob: str = Field(...)", "m.py")
    hits2 = scan_text("date_of_birth: str = Field(...)", "m.py")
    hits3 = scan_text("birthDate?: Date;", "m.d.ts")
    for hits in (hits1, hits2, hits3):
        assert any(h.bucket == "pii" and h.detail == "date_of_birth" for h in hits)


def test_pii_ignores_word_in_unrelated_context():
    # `dob` is a variable name but not a field declaration — skip.
    hits = scan_text("result = compute_dob(user)", "x.py")
    assert not any(h.bucket == "pii" for h in hits)


def test_pii_does_not_flag_soft_pii():
    # `email` is intentionally NOT in the strict vocabulary.
    hits = scan_text("email: str = Field(...)", "model.py")
    assert not any(h.bucket == "pii" for h in hits)


def test_pii_skips_comments():
    hits = scan_text("# ssn: str = Field(...)", "m.py")
    assert hits == []


def test_pii_iban_and_bank_account():
    hits = scan_text("iban: str = Field(...)", "model.py")
    assert any(h.bucket == "pii" and h.detail == "bank_account" for h in hits)


def test_pii_mrn_medical_record_number():
    hits = scan_text("    mrn = Column(String(20))", "patient.py")
    assert any(h.bucket == "pii" and h.detail == "medical_record_number" for h in hits)


# ── HIPAA detection ────────────────────────────────────────────────────────

def test_hipaa_python_hl7_import():
    hits = scan_text("import hl7", "parser.py")
    assert any(h.bucket == "hipaa" and "hl7" in h.sdk_label for h in hits)


def test_hipaa_fhir_resources_import():
    hits = scan_text("from fhir.resources import Patient", "m.py")
    assert any(h.bucket == "hipaa" and "fhir.resources" in h.sdk_label for h in hits)


def test_hipaa_node_fhir_kit_client():
    hits = scan_text("import { Client } from 'fhir-kit-client';", "m.ts")
    assert any(h.bucket == "hipaa" and "fhir-kit-client" in h.sdk_label for h in hits)


def test_hipaa_dep_pyhl7_in_requirements():
    hits = scan_text("pyhl7==0.2.0", "requirements.txt")
    assert any(h.bucket == "hipaa" and "pyhl7.dep" in h.sdk_label for h in hits)


def test_hipaa_phi_identifier():
    hits = scan_text("def encrypt_PHI(record):", "phi.py")
    assert any(h.bucket == "hipaa" and "PHI" in h.sdk_label for h in hits)


def test_hipaa_protected_health_info_snake_case():
    hits = scan_text("def store_protected_health_information(x):", "m.py")
    assert any(h.bucket == "hipaa" and "PHI.snake" in h.sdk_label for h in hits)


def test_hipaa_phi_word_in_unrelated_code_does_not_fire():
    # PHI must be a standalone word — substring matches like "PHIladelphia"
    # or "PHIlosophy" should NOT fire.
    hits = scan_text('city = "Philadelphia"', "m.py")
    assert not any(h.bucket == "hipaa" for h in hits)


# ── Region pin detection ───────────────────────────────────────────────────

def test_region_required_region_env():
    hits = scan_text("REQUIRED_REGION=eu-west-1", ".env")
    h = next(h for h in hits if h.bucket == "region")
    assert h.detail == "eu-west-1"


def test_region_data_residency():
    hits = scan_text("DATA_RESIDENCY=EU", ".env")
    h = next(h for h in hits if h.bucket == "region")
    assert h.detail == "EU"


def test_region_aws_region():
    hits = scan_text("AWS_REGION=eu-central-1", "Dockerfile")
    h = next(h for h in hits if h.bucket == "region")
    assert h.detail == "eu-central-1"


def test_region_azure_region():
    hits = scan_text("AZURE_REGION=westeurope", ".env")
    h = next(h for h in hits if h.bucket == "region")
    assert h.detail == "westeurope"


def test_region_gcp_region():
    hits = scan_text("GCP_REGION=europe-west4", ".env")
    h = next(h for h in hits if h.bucket == "region")
    assert h.detail == "europe-west4"


def test_region_cloudsdk_compute_region():
    hits = scan_text("CLOUDSDK_COMPUTE_REGION=us-east1", ".env")
    h = next(h for h in hits if h.bucket == "region")
    assert h.detail == "us-east1"


# ── scan_grep_lines ─────────────────────────────────────────────────────────

def test_scan_grep_lines_parses_filepath_lineno():
    grep = [
        "services/api/model.py:42:    ssn: str = Field(...)",
        "services/api/.env:5:DATA_RESIDENCY=EU",
        "services/api/main.py:1:import hl7",
        "no colon",
        "services/api/model.py:NOT_INT:nope",
    ]
    hits = scan_grep_lines(grep)
    buckets = {(h.bucket, h.detail) for h in hits}
    assert ("pii", "ssn") in buckets
    assert ("region", "EU") in buckets
    assert any(b == "hipaa" for b, _ in buckets)


# ── resolve() ────────────────────────────────────────────────────────────────

def _h(bucket: str, detail: str = "") -> ComplianceHit:
    return ComplianceHit(bucket=bucket, detail=detail, file="m.py",
                          line=1, sdk_label="x")


def test_resolve_empty_returns_all_negative():
    s = resolve([])
    assert s.pii_detected is False
    assert s.pii_fields == []
    assert s.hipaa_indicated is False
    assert s.region_pins == []


def test_resolve_pii_detected_when_pii_hits_present():
    s = resolve([_h("pii", "ssn"), _h("pii", "passport_number")])
    assert s.pii_detected is True
    assert s.pii_fields == ["passport_number", "ssn"]


def test_resolve_dedupes_pii_fields():
    s = resolve([_h("pii", "ssn"), _h("pii", "ssn")])
    assert s.pii_fields == ["ssn"]


def test_resolve_hipaa_indicated_when_any_hipaa_hit():
    s = resolve([_h("hipaa")])
    assert s.hipaa_indicated is True


def test_resolve_aggregates_region_pins_sorted_unique():
    s = resolve([
        _h("region", "eu-west-1"),
        _h("region", "eu-west-1"),
        _h("region", "EU"),
    ])
    assert s.region_pins == ["EU", "eu-west-1"]


def test_resolve_combined_all_three_buckets():
    s = resolve([
        _h("pii", "ssn"),
        _h("hipaa"),
        _h("region", "eu-west-1"),
    ])
    assert s.pii_detected is True
    assert s.hipaa_indicated is True
    assert s.region_pins == ["eu-west-1"]


def test_resolve_empty_detail_pii_does_not_set_flag():
    # A PII hit with no canonical detail (would be a resolver bug) is dropped.
    s = resolve([_h("pii", "")])
    assert s.pii_detected is False


# ── Mega-pattern ─────────────────────────────────────────────────────────────

def test_megapattern_matches_known_signal_lines():
    pat = re.compile(build_grep_megapattern())
    assert pat.search("    ssn: str = Field(...)")
    assert pat.search("import hl7")
    assert pat.search("REQUIRED_REGION=eu-west-1")
    assert pat.search("def encrypt_PHI(record):")
    assert not pat.search("def add(a, b): return a + b")
