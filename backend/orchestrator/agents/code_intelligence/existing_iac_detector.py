"""Detect repos that already manage their own infrastructure.

If a repo carries operations-level IaC (Terraform, CDK, CDKTF, Pulumi,
Bicep, ARM, standalone CloudFormation), Nephelix's iac_generator must
NOT generate competing Terraform — same principle as `use_existing_
artifacts` for Dockerfiles + Kubernetes manifests.  This module is a
pure detector: it sets `ArchitectureReport.has_existing_iac` and the
companion `existing_iac_paths` / `existing_iac_systems` lists so the
pipeline can route around the generator and so the wizard can show
"this repo already manages its own IaC — generation skipped" to the
operator.

Application-level IaC (Amplify Gen 2, Serverless Framework, AWS SAM,
Firebase) is NOT treated as "existing IaC" here — those declare what
the app needs and are consumed by the per-framework readers (Module B).

Detection vs reading
--------------------
We use cheap **filename probes**, not file parsing.  The presence of
any matching file is sufficient to flag the system; the path is captured
verbatim so the operator can find it.
"""
from __future__ import annotations
from dataclasses import dataclass
from typing import Callable, Iterable


# Caller supplies a way to enumerate repo files.  We accept either a
# list of file paths (cheaper — no I/O) or a callable that returns the
# list lazily.  Reusing the agent's pre-existing repo file index keeps
# us out of the sandbox round-trip path.
FileLister = Callable[[], Iterable[str]]


@dataclass
class IacDetection:
    system:  str                    # "terraform" | "cdk" | "cdktf" | "pulumi" | "bicep" | "arm" | "cloudformation"
    path:    str                    # repo-relative path of the file that triggered detection
    confidence: str = "high"        # "high" — clear marker, "medium" — heuristic


# (system_name, predicate(file_path) → bool, confidence).  Predicates
# are deliberately strict to keep false-positives low; a repo that
# happens to have a single `.tf` template file (e.g. test fixtures)
# would otherwise gate the entire pipeline.
def _is_terraform(p: str) -> bool:
    # Real Terraform projects always have `.tf` files at the repo root
    # or under `terraform/`, `infra/`, `infrastructure/`, `iac/`.
    if not (p.endswith(".tf") or p.endswith(".tf.json") or p.endswith(".tfvars")):
        return False
    parts = p.replace("\\", "/").split("/")
    if len(parts) == 1:
        return True
    head = parts[0].lower()
    return head in {"terraform", "infra", "infrastructure", "iac",
                    "deploy", "deployment", "deployments", "ops",
                    "tf", "tfmodules"}


def _is_cdk(p: str) -> bool:
    return p == "cdk.json" or p.endswith("/cdk.json")


def _is_cdktf(p: str) -> bool:
    return p == "cdktf.json" or p.endswith("/cdktf.json")


def _is_pulumi(p: str) -> bool:
    return (p.endswith("Pulumi.yaml") or p.endswith("Pulumi.yml")
            or p.endswith("Pulumi.dev.yaml") or p.endswith("Pulumi.prod.yaml"))


def _is_bicep(p: str) -> bool:
    return p.endswith(".bicep") or p.endswith(".bicepparam")


def _is_arm(p: str) -> bool:
    # ARM templates usually live under `arm/`, `azuredeploy/`, or are
    # named `azuredeploy.json` / `mainTemplate.json`.  We treat plain
    # `template.json` as ambiguous and require a known location.
    name = p.replace("\\", "/").rsplit("/", 1)[-1]
    if name in ("azuredeploy.json", "mainTemplate.json", "createUiDefinition.json"):
        return True
    parts = p.lower().split("/")
    return any(parts[i] in ("arm", "azuredeploy") for i in range(len(parts) - 1))


def _is_cloudformation(p: str) -> bool:
    # Plain CFN: cfn.yaml / cloudformation.yaml at root, or under
    # `cfn/` / `cloudformation/`.  We deliberately exclude SAM's
    # `template.yaml` — Module B `sam_reader` handles that (it's app-
    # level when the Serverless transform is present).
    name = p.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if name in ("cfn.yaml", "cfn.yml", "cloudformation.yaml", "cloudformation.yml"):
        return True
    head = p.split("/")[0].lower()
    return head in ("cfn", "cloudformation") and (p.endswith(".yaml") or p.endswith(".yml"))


_DETECTORS: tuple[tuple[str, Callable[[str], bool]], ...] = (
    ("terraform",     _is_terraform),
    ("cdktf",         _is_cdktf),
    ("cdk",           _is_cdk),
    ("pulumi",        _is_pulumi),
    ("bicep",         _is_bicep),
    ("arm",           _is_arm),
    ("cloudformation",_is_cloudformation),
)


def detect(repo_files: Iterable[str]) -> list[IacDetection]:
    """Return one detection per (system, path).  Empty list = no
    existing IaC — generation should proceed normally.

    `repo_files` is iterated once; pass a list (not a generator) when
    the caller wants to use it again.
    """
    out: list[IacDetection] = []
    seen: set[tuple[str, str]] = set()
    for path in repo_files:
        if not isinstance(path, str) or not path:
            continue
        # Normalise for cross-platform consistency.
        p = path.replace("\\", "/").lstrip("./")
        for system, predicate in _DETECTORS:
            if predicate(p):
                key = (system, p)
                if key in seen:
                    continue
                seen.add(key)
                out.append(IacDetection(system=system, path=p))
                break    # One detection per path is enough.
    return out


def summarise(detections: list[IacDetection]) -> tuple[list[str], list[str]]:
    """Reduce detections to the two arrays the schema carries:
    `existing_iac_systems` (sorted unique) and `existing_iac_paths`
    (in stable order)."""
    systems = sorted({d.system for d in detections})
    paths = sorted({d.path for d in detections})
    return systems, paths
