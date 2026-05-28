"""Phase 2 / Track J — Compliance Signals Resolver.

Detects three orthogonal compliance signals and rolls them into a single
`ComplianceSignals` object on the `ArchitectureReport`:

  * `pii_detected` + `pii_fields` — strictly-regulated personally-
    identifiable fields declared in models/DTOs (SSN, passport,
    credit-card number, date of birth, driver's license, tax id,
    bank account).  Casual `email` / `phone` / `address` are
    intentionally NOT in scope because they're too common to act on
    automatically; the operator can still see them in `inferred_saas`
    or by reading the source.

  * `hipaa_indicated` — HL7 / FHIR libraries, `PHI` /
    `protected_health_information` identifiers, dependency markers.

  * `region_pins` — explicit data-residency requests via env vars
    (`REQUIRED_REGION=…`, `DATA_RESIDENCY=…`, `AWS_REGION=…`,
    `AZURE_REGION=…`, `GCP_REGION=…`).  Each surfaced value drives the
    proposer to pin region selection.

When ANY signal fires the proposer should:
  * Enable KMS-everywhere encryption defaults.
  * Default to private subnets + VPC endpoints for managed services
    referenced by the app.
  * Force multi-AZ regardless of the user's HA toggle.
  * Pin the cluster region to the listed residency value.
"""
from __future__ import annotations
from dataclasses import dataclass
import re
from typing import Iterable

from backend.shared.schemas.pipeline_state import ComplianceSignals


# ── Hit type ─────────────────────────────────────────────────────────────────

@dataclass
class ComplianceHit:
    bucket:    str          # "pii" | "hipaa" | "region"
    detail:    str          # field name / dep name / region value (or "")
    file:      str
    line:      int
    sdk_label: str
    snippet:   str = ""


_ALLOWED_BUCKETS = frozenset({"pii", "hipaa", "region"})


# ── Strictly-regulated PII field-name vocabulary ─────────────────────────────
# Each entry is one "logical" field with the spellings we recognise.  When
# any spelling is detected, the canonical first entry is reported.

_PII_FIELDS: tuple[tuple[str, ...], ...] = (
    ("ssn", "social_security_number", "socialSecurityNumber"),
    ("credit_card_number", "creditCardNumber", "card_number", "cardNumber"),
    ("passport_number", "passport_no", "passportNumber"),
    ("date_of_birth", "dob", "birth_date", "birthDate", "dateOfBirth"),
    ("drivers_license", "driver_license", "driversLicense",
     "drivers_license_number"),
    ("tax_id", "tax_identifier", "taxId"),
    ("national_id", "nationalId", "government_id", "nationalIdentifier"),
    ("bank_account", "bank_account_number", "bankAccountNumber",
     "iban", "swift_code"),
    ("medical_record_number", "mrn", "medicalRecordNumber"),
)

# Flatten into a set we can quickly union against — kept lowercased.
_PII_ALL_FIELDS: set[str] = {f.lower() for group in _PII_FIELDS for f in group}

# Map every spelling → the canonical (first) name for that field.
_PII_CANONICAL: dict[str, str] = {
    f.lower(): group[0]
    for group in _PII_FIELDS
    for f in group
}


# ── PII line-context patterns ────────────────────────────────────────────────
# Match these on lines containing one of the PII field names; the capture
# group holds the matched field name so we can canonicalise it.

_PII_CONTEXTS: tuple[re.Pattern, ...] = (
    # Python type-hint / dataclass / Pydantic / SQLAlchemy column.
    # Accept any identifier as the type — `date`, `EmailStr`, `UUID`, a
    # user-defined type, etc.  The PII-keyword cheap pre-check keeps this
    # bounded; without it we'd never catch custom-typed fields.
    re.compile(rf"""^\s*([A-Za-z_]\w*)\s*[:=]\s*[A-Za-z_][\w.]*\b""",
               re.MULTILINE),
    # TypeScript interface / class field
    re.compile(rf"""^\s*(?:readonly\s+)?([A-Za-z_]\w*)\s*\??\s*:\s*"""
               rf"""(?:string|number|Date|boolean)\b""",
               re.MULTILINE),
    # JSON / JSON-Schema / OpenAPI key
    re.compile(rf"""^\s*['"]([A-Za-z_]\w*)['"]\s*:\s*"""),
    # SQL DDL — `CREATE TABLE` column lines.
    re.compile(rf"""^\s*([A-Za-z_]\w*)\s+(?:VARCHAR|CHAR|TEXT|INT|"""
               rf"""BIGINT|DATE|TIMESTAMP|NUMERIC|DECIMAL)""",
               re.IGNORECASE | re.MULTILINE),
    # Protobuf field declaration
    re.compile(rf"""^\s*(?:repeated\s+)?(?:string|int32|int64|bool|"""
               rf"""double|float)\s+([A-Za-z_]\w*)\s*=\s*\d+"""),
)


def _pii_fields_on_line(line: str) -> list[tuple[str, str]]:
    """Return [(canonical_name, raw_match), ...] for every PII-flagged
    field declaration on the line.  Empty when no recognised PII field
    appears in a declarative context.
    """
    out: list[tuple[str, str]] = []
    # First a cheap lowercase keyword check — if no PII keyword is on the
    # line at all, skip the regex sweep entirely (most lines won't have one).
    lowered = line.lower()
    if not any(f in lowered for f in _PII_ALL_FIELDS):
        return out
    seen: set[str] = set()
    for pat in _PII_CONTEXTS:
        for m in pat.finditer(line):
            name = (m.group(1) or "").lower()
            canonical = _PII_CANONICAL.get(name)
            if canonical and canonical not in seen:
                seen.add(canonical)
                out.append((canonical, m.group(1)))
    return out


# ── HIPAA patterns ──────────────────────────────────────────────────────────

_HIPAA_PATTERNS: tuple[tuple[str, str], ...] = (
    # Python imports
    (r"""\bimport\s+hl7\b""",                       "hl7.python.import"),
    (r"""\bfrom\s+hl7\b""",                          "hl7.python.from"),
    (r"""\bfrom\s+fhir\.resources\b""",              "fhir.resources.python"),
    (r"""\bfrom\s+fhirclient\b""",                   "fhirclient.python"),
    (r"""\bimport\s+hl7apy\b""",                     "hl7apy.python"),
    # JS / TS
    (r"""['"]hl7-standard['"]""",                    "hl7-standard.node"),
    (r"""['"]fhir-kit-client['"]""",                 "fhir-kit-client.node"),
    (r"""['"]fhirpath['"]""",                        "fhirpath.node"),
    # Dependency lines
    (r"""\bpyhl7\b""",                                "pyhl7.dep"),
    (r"""\bhl7apy\b""",                               "hl7apy.dep"),
    (r"""\bfhir\.resources\b""",                      "fhir.resources.dep"),
    # In-code identifiers — match PHI even when preceded by `_` (e.g.
    # `encrypt_PHI`), but not when it's a substring like "Philadelphia".
    (r"""(?:^|[^A-Za-z0-9])PHI(?![A-Za-z0-9])""",   "identifier.PHI"),
    (r"""(?:^|[^A-Za-z0-9])protected_health_information(?![A-Za-z0-9])""",
        "identifier.PHI.snake"),
)


# ── Region pin patterns ─────────────────────────────────────────────────────
# Each captures the region value as group 1.

_REGION_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"""\bREQUIRED_REGION\s*=\s*([A-Za-z0-9_\-]+)""",  "env.REQUIRED_REGION"),
    (r"""\bDATA_RESIDENCY\s*=\s*([A-Za-z0-9_\-]+)""",   "env.DATA_RESIDENCY"),
    (r"""\bAWS_REGION\s*=\s*([A-Za-z0-9_\-]+)""",       "env.AWS_REGION"),
    (r"""\bAZURE_REGION\s*=\s*([A-Za-z0-9_\-]+)""",     "env.AZURE_REGION"),
    (r"""\bGCP_REGION\s*=\s*([A-Za-z0-9_\-]+)""",       "env.GCP_REGION"),
    (r"""\bGOOGLE_CLOUD_REGION\s*=\s*([A-Za-z0-9_\-]+)""", "env.GOOGLE_CLOUD_REGION"),
    (r"""\bCLOUDSDK_COMPUTE_REGION\s*=\s*([A-Za-z0-9_\-]+)""",
        "env.CLOUDSDK_COMPUTE_REGION"),
)


# ── Mega-pattern ────────────────────────────────────────────────────────────

def build_grep_megapattern() -> str:
    triggers = list(_PII_ALL_FIELDS) + [
        # HIPAA
        r"\bimport\s+hl7\b", r"from\s+hl7\b", r"from\s+fhir\.resources",
        r"from\s+fhirclient\b", r"import\s+hl7apy",
        r"hl7-standard", r"fhir-kit-client", r"fhirpath",
        r"\bpyhl7\b", r"\bhl7apy\b", r"\bfhir\.resources\b",
        r"(?:^|[^A-Za-z0-9])PHI(?![A-Za-z0-9])",
        r"protected_health_information",
        # Regions
        r"\bREQUIRED_REGION\s*=",
        r"\bDATA_RESIDENCY\s*=",
        r"\bAWS_REGION\s*=", r"\bAZURE_REGION\s*=", r"\bGCP_REGION\s*=",
        r"\bGOOGLE_CLOUD_REGION\s*=", r"\bCLOUDSDK_COMPUTE_REGION\s*=",
    ]
    # PII triggers are bare words; wrap as standalone tokens.
    pii_alt = "|".join(re.escape(f) for f in _PII_ALL_FIELDS)
    triggers = [rf"\b(?:{pii_alt})\b"] + [t for t in triggers if t not in _PII_ALL_FIELDS]
    return "(" + "|".join(triggers) + ")"


# ── Scanners ────────────────────────────────────────────────────────────────

_HIPAA_COMPILED  = tuple((re.compile(p), label) for p, label in _HIPAA_PATTERNS)
_REGION_COMPILED = tuple((re.compile(p), label) for p, label in _REGION_PATTERNS)


def scan_text(text: str, file: str) -> list[ComplianceHit]:
    out: list[ComplianceHit] = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.rstrip()
        if not line:
            continue
        stripped = line.lstrip()
        if stripped.startswith(("#", "//", "/*", "*")):
            continue
        # ── PII (declarative-context filter applied inside helper) ──
        for canonical, _raw in _pii_fields_on_line(line):
            out.append(ComplianceHit(
                bucket="pii", detail=canonical,
                file=file, line=lineno,
                sdk_label="field.declaration", snippet=line[:200],
            ))
        # ── HIPAA ───────────────────────────────────────────────────
        for regex, label in _HIPAA_COMPILED:
            if regex.search(line):
                out.append(ComplianceHit(
                    bucket="hipaa", detail="",
                    file=file, line=lineno,
                    sdk_label=label, snippet=line[:200],
                ))
        # ── Region pins ────────────────────────────────────────────
        for regex, label in _REGION_COMPILED:
            m = regex.search(line)
            if m:
                out.append(ComplianceHit(
                    bucket="region", detail=m.group(1),
                    file=file, line=lineno,
                    sdk_label=label, snippet=line[:200],
                ))
    return out


def scan_grep_lines(lines: Iterable[str]) -> list[ComplianceHit]:
    out: list[ComplianceHit] = []
    for raw in lines:
        parts = raw.split(":", 2)
        if len(parts) < 3:
            continue
        filepath, lineno_s, content = parts
        try:
            base_line = int(lineno_s)
        except ValueError:
            continue
        for h in scan_text(content, filepath):
            h.line = base_line
            out.append(h)
    return out


# ── Resolve ──────────────────────────────────────────────────────────────────

def resolve(hits: list[ComplianceHit]) -> ComplianceSignals:
    """Aggregate every hit into a single `ComplianceSignals` block.

    Singleton output (unlike most other resolvers) because this signal
    is global to the deployment — the proposer reads it once.
    """
    pii_fields: set[str] = set()
    hipaa = False
    regions: set[str] = set()
    for h in hits:
        if h.bucket == "pii" and h.detail:
            pii_fields.add(h.detail)
        elif h.bucket == "hipaa":
            hipaa = True
        elif h.bucket == "region" and h.detail:
            regions.add(h.detail)
    return ComplianceSignals(
        pii_detected=bool(pii_fields),
        pii_fields=sorted(pii_fields),
        hipaa_indicated=hipaa,
        region_pins=sorted(regions),
    )
