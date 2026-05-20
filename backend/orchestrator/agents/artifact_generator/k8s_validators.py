"""Deterministic Kubernetes validation pipeline.

Mirrors iac_generator/validators.py (TerraformValidationPipeline):
same ValidationResult shape, same tmpdir+subprocess+timeout+cleanup
conventions, same graceful-skip-when-tool-absent behaviour as the
LocalStack handling there — so the artifact fix-loop reuses the exact
machinery.

Layers (short-circuit on first failure):
  0  fidelity   — passthrough manifests (existing_k8s / kompose) MUST
                  match the report: service/workload names ⊆ report
                  services, ports ⊆ known ports, no leftover ${...}/
                  placeholder.  SKIPPED for the synthesise path
                  (faithful by construction).
  I  YAML       — every file parses as YAML.
  II schema     — kubeconform (offline, schema-only); fallback
                  `kubectl apply --dry-run=client`; skip-flag if neither
                  binary is on PATH (NEVER a false failure).

Layer III (kube-linter policy/best-practice) is intentionally deferred
to a follow-up — this ships the correctness gate first.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import yaml

from backend.orchestrator.agents.iac_generator.validators import ValidationResult

logger = logging.getLogger(__name__)

_PLACEHOLDER_RE = re.compile(r"\$\{[^}]+\}|<[A-Z0-9_]+>|\bplaceholder\b", re.I)
_WORKLOAD_KINDS = {"Deployment", "StatefulSet", "DaemonSet", "Job",
                   "CronJob", "ReplicaSet", "Pod"}


def _k8s_name(raw: str) -> str:
    s = "".join(c if (c.isalnum() or c == "-") else "-" for c in str(raw).lower())
    return (s.strip("-") or "app")[:63]


class K8sValidationPipeline:
    def __init__(self) -> None:
        # Only kubeconform does OFFLINE schema validation.  `kubectl
        # --dry-run=client` still downloads the cluster OpenAPI and
        # therefore false-fails without a reachable cluster — which
        # violates the "never false-fail" constraint — so it is NOT
        # used as a fallback here.  No kubeconform → skip the schema
        # layer (Layer I already guarantees well-formed YAML).
        self.kubeconform = shutil.which("kubeconform")
        if self.kubeconform:
            logger.info("[k8s validation] kubeconform detected — schema check enabled")
        else:
            logger.info("[k8s validation] kubeconform not installed — schema layer will skip")

    # ── public entry ──────────────────────────────────────────────────────
    def validate(self, manifests: dict[str, str], report,
                 manifest_source: str) -> ValidationResult:
        if not manifests:
            return ValidationResult(passed=False, layer="yaml",
                                    error="no manifests produced")

        if manifest_source in ("existing_k8s", "kompose"):
            r = self._fidelity(manifests, report, manifest_source)
            if not r.passed:
                return r

        r = self._yaml(manifests)
        if not r.passed:
            return r

        return self._schema(manifests)

    # ── Layer 0: fidelity (passthrough only) ──────────────────────────────
    def _fidelity(self, manifests, report, source) -> ValidationResult:
        known_names = {_k8s_name(s.name) for s in (report.services or [])}
        known_names |= {s.name.lower() for s in (report.services or [])}
        all_ports: set[int] = set(report.exposed_ports or [])
        for s in (report.services or []):
            all_ports |= {int(p) for p in (s.exposed_ports or [])}

        problems: list[str] = []
        for fname, text in manifests.items():
            if _PLACEHOLDER_RE.search(text):
                m = _PLACEHOLDER_RE.search(text)
                problems.append(
                    f"{fname}: unresolved placeholder {m.group(0)!r} "
                    f"({source} manifest needs a real value)"
                )
            try:
                docs = [d for d in yaml.safe_load_all(text) if isinstance(d, dict)]
            except yaml.YAMLError:
                continue  # caught in Layer I
            for d in docs:
                kind = d.get("kind", "")
                meta = (d.get("metadata") or {})
                nm = str(meta.get("name", "")).lower()
                if kind in _WORKLOAD_KINDS or kind == "Service":
                    base = _k8s_name(nm)
                    if (nm and base not in known_names and nm not in known_names
                            and not any(nm.startswith(k) or k.startswith(nm)
                                        for k in known_names)):
                        problems.append(
                            f"{fname}: {kind} '{nm}' is not a service in the "
                            f"architecture report"
                        )
                if kind == "Service":
                    for p in ((d.get("spec") or {}).get("ports") or []):
                        port = p.get("port") or p.get("targetPort")
                        try:
                            port = int(port)
                        except (TypeError, ValueError):
                            continue
                        if all_ports and port not in all_ports:
                            problems.append(
                                f"{fname}: Service '{nm}' port {port} not in "
                                f"detected ports {sorted(all_ports)}"
                            )
        if problems:
            return ValidationResult(
                passed=False, layer="fidelity",
                error="manifest does not match architecture report:\n- "
                      + "\n- ".join(problems[:20]),
            )
        return ValidationResult(passed=True, layer="fidelity")

    # ── Layer I: YAML parse ───────────────────────────────────────────────
    def _yaml(self, manifests) -> ValidationResult:
        for fname, text in manifests.items():
            try:
                list(yaml.safe_load_all(text))
            except yaml.YAMLError as exc:
                return ValidationResult(
                    passed=False, layer="yaml",
                    error=f"{fname}: invalid YAML — {str(exc)[:400]}",
                )
        return ValidationResult(passed=True, layer="yaml")

    # ── Layer II: schema ──────────────────────────────────────────────────
    def _schema(self, manifests) -> ValidationResult:
        if not self.kubeconform:
            return ValidationResult(
                passed=True, layer="schema",
                error="skipped — kubeconform not installed",
            )
        tmp = tempfile.mkdtemp(prefix="nephelix_k8s_")
        try:
            for fname, text in manifests.items():
                safe = fname if fname.endswith((".yaml", ".yml")) else fname + ".yaml"
                (Path(tmp) / Path(safe).name).write_text(text, encoding="utf-8")
            return self._run_kubeconform(tmp)
        except subprocess.TimeoutExpired:
            return ValidationResult(passed=False, layer="schema",
                                    error="schema validation timed out")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _run_kubeconform(self, tmp: str) -> ValidationResult:
        r = subprocess.run(
            ["kubeconform", "-strict", "-summary", "-ignore-missing-schemas",
             "-output", "json", tmp],
            cwd=tmp, capture_output=True, text=True, timeout=60,
        )
        if r.returncode == 0:
            return ValidationResult(passed=True, layer="schema")
        errs: list[str] = []
        try:
            data = json.loads(r.stdout or "{}")
            for res in (data.get("resources") or []):
                if res.get("status") in ("statusError", "statusInvalid"):
                    loc = res.get("filename", "")
                    errs.append(f"{loc}: {res.get('msg', 'schema error')}")
        except json.JSONDecodeError:
            errs.append((r.stdout or r.stderr or "").strip()[:500])
        return ValidationResult(
            passed=False, layer="schema",
            error="kubeconform:\n" + "\n".join(errs[:20] or ["schema invalid"]),
        )
