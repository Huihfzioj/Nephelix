"""Phase 2 / Track G — Workflow / Orchestrator Resolver.

Detects deployable workflow-engine artifacts in the repo and populates
`ArchitectureReport.workflows` with one `WorkflowDefinition` per file
the platform should provision separately from regular services.

Supported kinds:

  * `step_functions`  — AWS Step Functions ASL files (`*.asl.json`,
                        embedded `"StartAt"` JSON, SAM
                        `AWS::Serverless::StateMachine`,
                        `aws_sfn_state_machine` Terraform refs).
  * `logic_app`       — Azure Logic Apps `workflow.json`.
  * `cloud_workflow`  — GCP Cloud Workflows YAML referencing
                        `workflows.googleapis.com` or the canonical
                        `- call: googleapis.…` shape.
  * `airflow_dag`     — Files importing `airflow.DAG` or using the
                        `@dag` decorator.
  * `prefect_flow`    — `@flow` decorator from `prefect`.
  * `dagster_job`     — `@job` / `@asset` / `@op` decorators from
                        `dagster`.

For each kind we extract a workflow `name` when it appears on the
matching line (DAG id, flow name, job name); otherwise we fall back to
the file's basename without extension.  `states` is left at 0 for the
first cut — counting requires real parsing of the workflow file body
and is a polish-pass enhancement.
"""
from __future__ import annotations
from dataclasses import dataclass
import re
from pathlib import PurePosixPath
from typing import Iterable

from backend.shared.schemas.pipeline_state import WorkflowDefinition


# ── Hit type ─────────────────────────────────────────────────────────────────

@dataclass
class WorkflowHit:
    kind:      str            # one of _ALLOWED_KINDS
    file:      str
    line:      int
    name:      str = ""       # extracted from the line where the pattern matched
    sdk_label: str = ""
    snippet:   str = ""


_ALLOWED_KINDS = frozenset({
    "step_functions", "logic_app", "cloud_workflow",
    "airflow_dag", "prefect_flow", "dagster_job",
})


# ── Patterns ────────────────────────────────────────────────────────────────
# Each entry: (regex, kind, sdk_label, name_group_idx).
# `name_group_idx > 0` means group N captures the workflow's logical name.

_PATTERNS: tuple[tuple[str, str, str, int], ...] = (
    # ── AWS Step Functions ────────────────────────────────────────
    (r'"StartAt"\s*:\s*"([^"]+)"',
        "step_functions", "asl.StartAt", 1),     # the starting state name
    (r'"States"\s*:\s*\{',
        "step_functions", "asl.States", 0),
    (r'AWS::Serverless::StateMachine',
        "step_functions", "sam.StateMachine", 0),
    (r'AWS::StepFunctions::StateMachine',
        "step_functions", "cfn.StateMachine", 0),
    (r'\baws_sfn_state_machine\b',
        "step_functions", "terraform.sfn", 0),

    # ── Azure Logic Apps ──────────────────────────────────────────
    (r'"\$schema"\s*:\s*"https://schema\.management\.azure\.com/schemas/[0-9-]+/workflowdefinition\.json',
        "logic_app", "schema.workflowDefinition", 0),
    (r'"workflowDefinition"\s*:\s*\{',
        "logic_app", "ARM.workflowDefinition", 0),
    (r'\bMicrosoft\.Logic/workflows\b',
        "logic_app", "ARM.resource", 0),

    # ── GCP Cloud Workflows ───────────────────────────────────────
    (r'workflows\.googleapis\.com',
        "cloud_workflow", "endpoint", 0),
    (r'^\s*-\s*call:\s*googleapis\.',
        "cloud_workflow", "yaml.call.googleapis", 0),
    (r'\bgoogle_workflows_workflow\b',
        "cloud_workflow", "terraform.workflows", 0),
    (r'\bgcloud\s+workflows\s+deploy\b',
        "cloud_workflow", "cli.deploy", 0),

    # ── Airflow DAGs ──────────────────────────────────────────────
    # Import — strong signal a file is a DAG.
    (r'^\s*from\s+airflow(?:\.\w+)*\s+import\b',
        "airflow_dag", "import", 0),
    # Imperative DAG construction with named id.
    (r'\bDAG\(\s*dag_id\s*=\s*["\']([^"\']+)["\']',
        "airflow_dag", "DAG.dag_id_kwarg", 1),
    (r'\bDAG\(\s*["\']([^"\']+)["\']',
        "airflow_dag", "DAG.positional_id", 1),
    # @dag decorator (TaskFlow API).
    (r'@dag\s*\(\s*dag_id\s*=\s*["\']([^"\']+)["\']',
        "airflow_dag", "@dag.dag_id", 1),
    (r'@dag\s*\(',
        "airflow_dag", "@dag.decorator", 0),

    # ── Prefect flows ─────────────────────────────────────────────
    (r'^\s*from\s+prefect\s+import\b',
        "prefect_flow", "import", 0),
    (r'@flow\s*\(\s*name\s*=\s*["\']([^"\']+)["\']',
        "prefect_flow", "@flow.named", 1),
    (r'@flow\s*\(',
        "prefect_flow", "@flow.bare", 0),
    (r'@flow\s*$',
        "prefect_flow", "@flow.bare", 0),

    # ── Dagster jobs ──────────────────────────────────────────────
    (r'^\s*from\s+dagster\s+import\b',
        "dagster_job", "import", 0),
    (r'@job\s*\(\s*name\s*=\s*["\']([^"\']+)["\']',
        "dagster_job", "@job.named", 1),
    (r'@job\s*\(',
        "dagster_job", "@job.bare", 0),
    (r'@asset\s*\(',
        "dagster_job", "@asset.bare", 0),
    (r'@op\s*\(',
        "dagster_job", "@op.bare", 0),
)


# ── Mega-pattern ─────────────────────────────────────────────────────────────

_GREP_TRIGGERS: tuple[str, ...] = (
    # Step Functions
    r'"StartAt"\s*:', r'"States"\s*:\s*\{',
    r'AWS::Serverless::StateMachine', r'AWS::StepFunctions::StateMachine',
    r'\baws_sfn_state_machine\b',
    # Logic Apps
    r'workflowdefinition\.json',
    r'"workflowDefinition"\s*:\s*\{',
    r'Microsoft\.Logic/workflows',
    # Cloud Workflows
    r'workflows\.googleapis\.com',
    r'^\s*-\s*call:\s*googleapis\.',
    r'\bgoogle_workflows_workflow\b',
    r'gcloud\s+workflows\s+deploy',
    # Airflow
    r'from\s+airflow(?:\.\w+)*\s+import\b',
    r'\bDAG\(', r'@dag\(',
    # Prefect
    r'from\s+prefect\s+import\b',
    r'@flow\(', r'@flow\s*$',
    # Dagster
    r'from\s+dagster\s+import\b',
    r'@job\(', r'@asset\(', r'@op\(',
)


def build_grep_megapattern() -> str:
    return "(" + "|".join(_GREP_TRIGGERS) + ")"


# ── Scanners ────────────────────────────────────────────────────────────────

_COMPILED = tuple(
    (re.compile(p, re.MULTILINE), kind, label, g)
    for p, kind, label, g in _PATTERNS
)


def scan_text(text: str, file: str) -> list[WorkflowHit]:
    """Line-oriented scan, but `re.MULTILINE` lets `^`-anchored patterns
    work against the joined `content` lines that come from grep output.

    Comments dropped to keep example/snippet lines from leaking through.
    """
    out: list[WorkflowHit] = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.rstrip()
        if not line:
            continue
        stripped = line.lstrip()
        # JSON doesn't really have comments; skip Python/JS comments only.
        if stripped.startswith(("#", "//", "/*", "*")):
            continue
        for regex, kind, label, g in _COMPILED:
            if kind not in _ALLOWED_KINDS:
                continue
            m = regex.search(line)
            if not m:
                continue
            name = ""
            if g and m.lastindex and m.lastindex >= g:
                try:
                    name = m.group(g) or ""
                except IndexError:
                    name = ""
            out.append(WorkflowHit(
                kind=kind, file=file, line=lineno,
                name=name, sdk_label=label, snippet=line[:200],
            ))
    return out


def scan_grep_lines(lines: Iterable[str]) -> list[WorkflowHit]:
    """Re-scan `filepath:lineno:content` grep output."""
    out: list[WorkflowHit] = []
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


# ── Filename-based kind reinforcement ────────────────────────────────────────
# Some kinds have unmistakable file conventions; reinforce/override the
# content-based kind when the path makes it certain.

def _kind_from_filename(file: str) -> str:
    fp = file.replace("\\", "/").lower()
    base = PurePosixPath(fp).name
    if base.endswith(".asl.json"):
        return "step_functions"
    if base == "workflow.json":
        return "logic_app"
    if base.endswith(".workflows.yaml") or base.endswith(".workflows.yml"):
        return "cloud_workflow"
    # Airflow convention — files under a top-level `dags/` directory.
    if "/dags/" in fp + "/" or fp.startswith("dags/"):
        return "airflow_dag"
    return ""


# ── Aggregation ──────────────────────────────────────────────────────────────

def _basename_no_ext(file: str) -> str:
    """Strip extension(s) for display.  Two compound conventions —
    `mydag.asl.json` and `ingest.workflows.yaml` — get both suffixes
    stripped; everything else loses just the trailing one."""
    p = PurePosixPath(file.replace("\\", "/"))
    name = p.name
    lowered = name.lower()
    for compound in (".asl.json", ".workflows.yaml", ".workflows.yml"):
        if lowered.endswith(compound):
            return name[: -len(compound)]
    # Generic single-suffix strip.
    if p.suffix:
        return name[: -len(p.suffix)]
    return name


# Heuristic priority: kinds with the strongest single-line evidence win
# over weaker ones when the same file matches multiple patterns
# (e.g. an Airflow DAG file with an embedded JSON snippet).
_KIND_PRIORITY = {
    "step_functions": 3, "logic_app": 3, "cloud_workflow": 3,
    "airflow_dag":    2, "prefect_flow": 2, "dagster_job": 2,
}


def resolve(hits: list[WorkflowHit]) -> list[WorkflowDefinition]:
    """Aggregate hits into one `WorkflowDefinition` per file.

    Per-file resolution:
      * Determine the kind from the filename when unambiguous; otherwise
        pick the highest-priority kind among the hits, breaking ties by
        first-occurrence line number.
      * Pick the first non-empty extracted name; fall back to the
        file's basename (sans extension) — gives a stable display name
        for downstream consumers.
    """
    by_file: dict[str, list[WorkflowHit]] = {}
    for h in hits:
        if h.kind not in _ALLOWED_KINDS:
            continue
        by_file.setdefault(h.file, []).append(h)

    out: list[WorkflowDefinition] = []
    for file, hs in by_file.items():
        # 1) Filename hint, if any, is authoritative.
        fname_kind = _kind_from_filename(file)
        if fname_kind:
            kind = fname_kind
        else:
            # 2) Priority + earliest line.
            hs_sorted = sorted(hs, key=lambda h: (-_KIND_PRIORITY.get(h.kind, 0), h.line))
            kind = hs_sorted[0].kind

        named = next((h.name for h in hs if h.name and h.kind == kind), "")
        name = named or _basename_no_ext(file)
        out.append(WorkflowDefinition(
            kind=kind, name=name, file=file, states=0,
        ))

    # Stable ordering: kind alpha then file.
    out.sort(key=lambda w: (w.kind, w.file))
    return out
