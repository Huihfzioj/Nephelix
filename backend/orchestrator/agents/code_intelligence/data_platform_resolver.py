"""Phase 2 / Track H — Data Platform Integration Resolver.

Detects connections to external analytical / warehouse platforms
(BigQuery, Snowflake, Redshift, Databricks) plus in-repo dbt projects.
Each detected platform becomes a `DataPlatformIntegration` entry on
`ArchitectureReport.data_integrations`.

`requires_provisioning`:
  * **False** for BigQuery / Snowflake / Redshift / Databricks — the
    warehouse already exists; the app only needs credentials / network
    access to it.  The proposer translates each entry into env-var
    wiring + IAM/firewall rules, not new warehouse infra.
  * **True** for `dbt` when a dbt project is present in the repo — the
    platform must provision a runtime (managed dbt Cloud trigger, an
    Airflow DAG calling `DbtRunOperator`, a scheduled container, …).
"""
from __future__ import annotations
from dataclasses import dataclass
import re
from typing import Callable, Iterable

from backend.shared.schemas.pipeline_state import (
    DataPlatformIntegration, CodeReference, ServiceInfo,
)


# ── Hit type ─────────────────────────────────────────────────────────────────

@dataclass
class DataPlatformHit:
    kind:      str            # one of _ALLOWED_KINDS
    file:      str
    line:      int
    sdk_label: str
    snippet:   str = ""


_ALLOWED_KINDS = frozenset({
    "bigquery", "snowflake", "redshift", "databricks", "dbt",
})


# ── Patterns ────────────────────────────────────────────────────────────────
# Each entry: (regex, kind, sdk_label).

_PATTERNS: tuple[tuple[str, str, str], ...] = (
    # ── BigQuery ──────────────────────────────────────────────────
    (r"""\bfrom\s+google\.cloud\s+import\s+bigquery""",
        "bigquery", "google.cloud.bigquery.import"),
    (r"""\bgoogle-cloud-bigquery\b""",
        "bigquery", "google-cloud-bigquery.dep"),
    (r"""\bbigquery\.Client\s*\(""",
        "bigquery", "bigquery.client"),
    (r"""['"]@google-cloud/bigquery['"]""",
        "bigquery", "@google-cloud/bigquery.node"),
    (r"""\bBigQuery\s*\(\s*\)""",
        "bigquery", "@google-cloud/bigquery.ctor"),
    (r"""\bGOOGLE_BIGQUERY_(?:DATASET|PROJECT)\b""",
        "bigquery", "bigquery.env"),

    # ── Snowflake ─────────────────────────────────────────────────
    (r"""\bimport\s+snowflake\.connector\b""",
        "snowflake", "snowflake.connector.python"),
    (r"""\bsnowflake\.connector\.connect\s*\(""",
        "snowflake", "snowflake.connector.connect"),
    (r"""\bsnowflake-sqlalchemy\b""",
        "snowflake", "snowflake-sqlalchemy.dep"),
    (r"""['"]snowflake-sdk['"]""",
        "snowflake", "snowflake-sdk.node"),
    (r"""\bSNOWFLAKE_(?:ACCOUNT|USER|PASSWORD|WAREHOUSE|DATABASE|SCHEMA|ROLE)\b""",
        "snowflake", "snowflake.env"),
    (r"""snowflake://[^\s'"]+""",
        "snowflake", "snowflake.sqlalchemy.url"),

    # ── Redshift ──────────────────────────────────────────────────
    (r"""\bimport\s+redshift_connector\b""",
        "redshift", "redshift_connector.python"),
    (r"""\bredshift_connector\.connect\s*\(""",
        "redshift", "redshift_connector.connect"),
    (r"""['"]@aws-sdk/client-redshift(?:-data)?['"]""",
        "redshift", "@aws-sdk.redshift"),
    (r"""\b\.redshift\.amazonaws\.com\b""",
        "redshift", "redshift.endpoint"),
    (r"""\bredshift-data\s+execute-statement\b""",
        "redshift", "redshift-data.cli"),
    (r"""\bREDSHIFT_(?:HOST|CLUSTER|DATABASE|USER|PASSWORD)\b""",
        "redshift", "redshift.env"),

    # ── Databricks ────────────────────────────────────────────────
    (r"""\bfrom\s+databricks\b""",
        "databricks", "databricks.python"),
    (r"""\bimport\s+databricks\b""",
        "databricks", "databricks.python.import"),
    (r"""\bdatabricks\.sql\.connect\s*\(""",
        "databricks", "databricks.sql.connect"),
    (r"""\bdatabricks-sdk\b""",
        "databricks", "databricks-sdk.dep"),
    (r"""\bdatabricks-cli\b""",
        "databricks", "databricks-cli.dep"),
    (r"""\bdbutils\.""",
        "databricks", "databricks.dbutils"),
    (r"""\bdatabricks-connect\b""",
        "databricks", "databricks-connect.dep"),
    (r"""\bDATABRICKS_(?:HOST|TOKEN|WORKSPACE_URL|CLIENT_ID|CLIENT_SECRET)\b""",
        "databricks", "databricks.env"),

    # ── dbt ───────────────────────────────────────────────────────
    # Distinctive top-level keys from dbt_project.yml.
    (r"""^\s*profile:\s*['"]?[\w\-]+""",
        "dbt", "dbt_project.profile"),
    (r"""^\s*model-paths:\s*\[""",
        "dbt", "dbt_project.model_paths"),
    (r"""^\s*target-path:\s*['"]?\w+""",
        "dbt", "dbt_project.target_path"),
    # Package deps.
    (r"""\bdbt-(?:core|bigquery|snowflake|redshift|databricks|postgres|spark)\b""",
        "dbt", "dbt.adapter.dep"),
    # CLI invocations in shell scripts / Dockerfiles / CI files.
    (r"""\bdbt\s+(?:run|build|test|seed|snapshot|deps|compile)\b""",
        "dbt", "dbt.cli"),
    # Python import (macros tests / programmatic invocation).
    (r"""\bfrom\s+dbt\.""",
        "dbt", "dbt.python.import"),
)


# ── Mega-pattern ─────────────────────────────────────────────────────────────

_GREP_TRIGGERS: tuple[str, ...] = (
    # BigQuery
    r"from\s+google\.cloud\s+import\s+bigquery",
    r"google-cloud-bigquery",
    r"bigquery\.Client\(",
    r"@google-cloud/bigquery",
    r"\bBigQuery\s*\(\s*\)",
    r"\bGOOGLE_BIGQUERY_(?:DATASET|PROJECT)\b",
    # Snowflake
    r"import\s+snowflake\.connector",
    r"snowflake\.connector\.connect\(",
    r"snowflake-sqlalchemy", r"['\"]snowflake-sdk['\"]",
    r"\bSNOWFLAKE_(?:ACCOUNT|USER|PASSWORD|WAREHOUSE|DATABASE|SCHEMA|ROLE)\b",
    r"snowflake://",
    # Redshift
    r"import\s+redshift_connector\b",
    r"redshift_connector\.connect\(",
    r"@aws-sdk/client-redshift",
    r"\.redshift\.amazonaws\.com\b",
    r"redshift-data\s+execute-statement",
    r"\bREDSHIFT_(?:HOST|CLUSTER|DATABASE|USER|PASSWORD)\b",
    # Databricks
    r"from\s+databricks\b", r"import\s+databricks\b",
    r"databricks\.sql\.connect\(",
    r"\bdatabricks-sdk\b", r"\bdatabricks-cli\b",
    r"\bdbutils\.", r"\bdatabricks-connect\b",
    r"\bDATABRICKS_(?:HOST|TOKEN|WORKSPACE_URL|CLIENT_ID|CLIENT_SECRET)\b",
    # dbt
    r"^\s*profile:\s*['\"]?[\w\-]+",
    r"^\s*model-paths:\s*\[",
    r"^\s*target-path:\s*['\"]?\w+",
    r"\bdbt-(?:core|bigquery|snowflake|redshift|databricks|postgres|spark)\b",
    r"\bdbt\s+(?:run|build|test|seed|snapshot|deps|compile)\b",
    r"\bfrom\s+dbt\.",
)


def build_grep_megapattern() -> str:
    return "(" + "|".join(_GREP_TRIGGERS) + ")"


# ── Scanners ────────────────────────────────────────────────────────────────

_COMPILED = tuple(
    (re.compile(p, re.MULTILINE), kind, label) for p, kind, label in _PATTERNS
)


def scan_text(text: str, file: str) -> list[DataPlatformHit]:
    out: list[DataPlatformHit] = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.rstrip()
        if not line:
            continue
        stripped = line.lstrip()
        if stripped.startswith(("#", "//", "/*", "*")):
            continue
        for regex, kind, label in _COMPILED:
            if kind not in _ALLOWED_KINDS:
                continue
            if regex.search(line):
                out.append(DataPlatformHit(
                    kind=kind, file=file, line=lineno,
                    sdk_label=label, snippet=line[:200],
                ))
    return out


def scan_grep_lines(lines: Iterable[str]) -> list[DataPlatformHit]:
    out: list[DataPlatformHit] = []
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


# ── Filename hints ──────────────────────────────────────────────────────────
# A grep hit on a path component like `dbt_project.yml` is strong evidence
# even when the content patterns don't fire on the matched line.

def file_implies_kind(file: str) -> str:
    fp = file.replace("\\", "/").lower()
    base = fp.rsplit("/", 1)[-1]
    if base == "dbt_project.yml":
        return "dbt"
    return ""


# ── Resolution ──────────────────────────────────────────────────────────────

# True ⇒ the platform must emit deployable artifacts (not just env wiring).
_REQUIRES_PROVISIONING = {"dbt"}


def resolve(
    hits: list[DataPlatformHit],
    hit_to_service: Callable[[DataPlatformHit], str],
) -> list[DataPlatformIntegration]:
    """Aggregate hits per kind into `DataPlatformIntegration` entries.

    `hit_to_service` attributes each call site to the service whose
    source contains it (longest-prefix-match builder shipped below).
    """
    refs_by_kind: dict[str, list[CodeReference]] = {}
    files_by_kind: dict[str, set[str]] = {}
    for h in hits:
        if h.kind not in _ALLOWED_KINDS:
            continue
        svc = hit_to_service(h) or "(unknown)"
        refs_by_kind.setdefault(h.kind, []).append(CodeReference(
            service_name=svc, file=h.file, line=h.line, snippet=h.snippet,
        ))
        files_by_kind.setdefault(h.kind, set()).add(h.file)

    out: list[DataPlatformIntegration] = []
    for kind, refs in refs_by_kind.items():
        # `requires_provisioning` is True for dbt ONLY when we have file-level
        # evidence (otherwise a mention in a README or comment alone wouldn't
        # justify spinning up a dbt runtime).
        provision = kind in _REQUIRES_PROVISIONING and bool(files_by_kind.get(kind))
        out.append(DataPlatformIntegration(
            kind=kind,
            references=refs,
            requires_provisioning=provision,
        ))
    out.sort(key=lambda d: d.kind)
    return out


# ── File-path → service helper ──────────────────────────────────────────────

def make_file_to_service(services: list[ServiceInfo]) -> Callable[[DataPlatformHit], str]:
    """Longest-prefix-match resolver mirroring the other tracks."""
    norm: list[tuple[str, str]] = []
    fallback = ""
    for s in services:
        path = (s.path or "").replace("\\", "/").strip("/")
        if not path or path == ".":
            fallback = fallback or s.name
            continue
        norm.append((path + "/", s.name))
    norm.sort(key=lambda t: len(t[0]), reverse=True)

    def _resolve(hit: DataPlatformHit) -> str:
        fp = hit.file.replace("\\", "/").lstrip("/")
        for prefix, name in norm:
            if fp.startswith(prefix):
                return name
        return fallback

    return _resolve
