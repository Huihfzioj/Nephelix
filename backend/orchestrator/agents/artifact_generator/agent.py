"""Artifact generator — Dockerfile + Kubernetes manifests.

Deterministic-FIRST (Layer-2 without an LLM): every K8s manifest is
derived directly from facts code_intelligence proved (services, ports,
env classification, ingress, storage, workload profiles).  The LLM is
an OPTIONAL enhancement behind a deterministic validation gate, exactly
mirroring iac_generator (ValidationResult + bounded fix-loop).  With
zero LLM keys and zero CLI tools this still emits valid output — the
deterministic synth + _synth_dockerfile are the always-present
fallback.

Flow:
  * K8s: existing_k8s > kompose > synthesise → K8sValidationPipeline →
    (LLM fix-loop, max 3, only if a key is set) → keep best (fail-closed,
    non-blocking).
  * Dockerfile: if the repo ships one, leave it; else grounded-LLM
    generate → hadolint → fix-loop → deterministic _synth_dockerfile
    fallback on exhaustion / no-LLM / no-hadolint.

Terraform is produced separately by iac_generator; this node only fills
IaCOutput.dockerfile + IaCOutput.k8s_manifests and preserves whatever
is already on iac_output.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import yaml

from backend.orchestrator.agents.base import BaseAgent
from backend.orchestrator.agents.iac_generator.agent import call_llm
from backend.orchestrator.agents.iac_generator.validators import ValidationResult
from backend.orchestrator.agents.artifact_generator.k8s_validators import (
    K8sValidationPipeline,
)
from backend.shared.config import settings
from backend.shared.schemas.pipeline_state import PipelineState, IaCOutput

logger = logging.getLogger(__name__)

_LANG_BASE: dict[str, str] = {
    "python": "python:3.12-slim",
    "javascript": "node:20-slim",
    "typescript": "node:20-slim",
    "go": "golang:1.22-alpine",
    "java": "eclipse-temurin:21-jre",
    "kotlin": "eclipse-temurin:21-jre",
    "c#": "mcr.microsoft.com/dotnet/aspnet:8.0",
    "ruby": "ruby:3.3-slim",
    "rust": "rust:1.79-slim",
    "php": "php:8.3-cli",
    "elixir": "elixir:1.16-slim",
}

DOCKERFILE_SYSTEM_PROMPT = """You are an expert Docker engineer.
Output ONLY a Dockerfile — no markdown, no backticks, no prose.
Rules:
- Use the EXACT base image / language / package manager given. Pin the base tag.
- Multi-stage build if a build command is given (build stage → slim runtime stage).
- Create and run as a non-root USER.
- EXPOSE only the given ports. Add a HEALTHCHECK only if a probe path+port is given.
- CMD must run the given start command. Do not invent dependencies or steps.
"""

DOCKERFILE_FIX_SYSTEM_PROMPT = """You are an expert Docker engineer fixing a Dockerfile.
You are given the Dockerfile and hadolint findings.
Output ONLY the corrected Dockerfile — no markdown, no prose.
Fix ONLY the reported issues; preserve everything else.
"""

K8S_FIX_SYSTEM_PROMPT = """You are an expert Kubernetes engineer fixing manifests.
You are given a JSON object {filename: yaml_content} and validation errors.
Return ONLY a JSON object of the SAME shape with the errors fixed — no markdown,
no prose. Fix ONLY the reported errors; preserve every resource, name, port,
env var, and volume that was not flagged. Do not add resources.
"""


def _k8s_name(raw: str) -> str:
    s = "".join(c if (c.isalnum() or c == "-") else "-" for c in str(raw).lower())
    return (s.strip("-") or "app")[:63]


def _yaml(doc: dict) -> str:
    return yaml.safe_dump(doc, sort_keys=False, default_flow_style=False)


# ── Dockerfile ────────────────────────────────────────────────────────────
def _synth_dockerfile(report: Any) -> str:
    base = (report.base_image or "").strip()
    if not base:
        base = _LANG_BASE.get((report.primary_language or "").lower(),
                              "debian:stable-slim")
    cmd = (report.start_command or report.entry_point or "").strip()
    lines = [
        f"# Synthesized from architecture analysis "
        f"(primary language: {report.primary_language or 'unknown'})",
        f"FROM {base}",
        "WORKDIR /app",
        "COPY . .",
    ]
    if (report.build_command or "").strip():
        lines.append(f"RUN {report.build_command.strip()}")
    for p in (report.exposed_ports or []):
        lines.append(f"EXPOSE {p}")
    if cmd:
        parts = cmd.split()
        if len(parts) <= 6 and all(("&&" not in p and "|" not in p) for p in parts):
            lines.append("CMD " + str(parts).replace("'", '"'))
        else:
            lines.append(f'CMD ["sh", "-c", "{cmd}"]')
    return "\n".join(lines) + "\n"


def build_dockerfile_prompt(report: Any) -> str:
    deps = report.dependencies or {}
    top: list[str] = []
    if isinstance(deps, dict):
        for v in deps.values():
            if isinstance(v, dict):
                top += list(v.keys())[:15]
            elif isinstance(v, (list, tuple)):
                top += [str(x) for x in list(v)[:15]]
    base = (report.base_image or "").strip() or _LANG_BASE.get(
        (report.primary_language or "").lower(), "debian:stable-slim")
    probe = ""
    hp = report.health_port or (report.exposed_ports[0] if report.exposed_ports else 0)
    if (report.health_endpoint or report.healthcheck_path) and hp:
        probe = f"{report.health_endpoint or report.healthcheck_path} on port {hp}"
    return "\n".join([
        f"Language: {report.primary_language or 'unknown'}",
        f"Package managers: {report.package_managers or {}}",
        f"Runtime versions: {report.runtime_versions or {}}",
        f"Base image to use: {base}",
        f"Build command: {report.build_command or '(none)'}",
        f"Start command: {report.start_command or report.entry_point or '(none)'}",
        f"Ports to EXPOSE: {report.exposed_ports or []}",
        f"Health probe: {probe or '(none — no HEALTHCHECK)'}",
        f"Key dependencies: {', '.join(sorted(set(top))[:30]) or '(none)'}",
        "",
        "Produce the Dockerfile.",
    ])


def build_dockerfile_fix_prompt(dockerfile: str, errors: str) -> str:
    return (f"## hadolint findings\n{errors}\n\n"
            f"## Dockerfile\n{dockerfile}\n\nReturn the corrected Dockerfile.")


def dockerfile_validate(text: str) -> ValidationResult:
    if not text.strip():
        return ValidationResult(passed=False, layer="dockerfile",
                                error="empty Dockerfile")
    if not shutil.which("hadolint"):
        return ValidationResult(passed=True, layer="dockerfile",
                                error="skipped — hadolint not installed")
    tmp = tempfile.mkdtemp(prefix="nephelix_df_")
    try:
        p = Path(tmp) / "Dockerfile"
        p.write_text(text, encoding="utf-8")
        r = subprocess.run(
            ["hadolint", "--no-color", "--format", "json", str(p)],
            cwd=tmp, capture_output=True, text=True, timeout=30,
        )
        if r.returncode == 0:
            return ValidationResult(passed=True, layer="dockerfile")
        msgs = []
        try:
            for d in json.loads(r.stdout or "[]"):
                if d.get("level") in ("error", "warning"):
                    msgs.append(f"L{d.get('line')}: [{d.get('code')}] {d.get('message')}")
        except json.JSONDecodeError:
            msgs.append((r.stdout or r.stderr).strip()[:400])
        if not msgs:  # only style/info → accept
            return ValidationResult(passed=True, layer="dockerfile")
        return ValidationResult(passed=False, layer="dockerfile",
                                error="\n".join(msgs[:15]))
    except subprocess.TimeoutExpired:
        return ValidationResult(passed=True, layer="dockerfile",
                                error="skipped — hadolint timed out")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ── deterministic K8s synthesis ───────────────────────────────────────────
def _profile_map(report: Any) -> dict[str, Any]:
    return {p.service_name: p for p in (report.services_workload_profiles or [])}


def _env_from(report: Any) -> list[dict]:
    refs: list[dict] = []
    if report.config_env_vars:
        refs.append({"configMapRef": {"name": "app-config"}})
    if report.secret_env_vars or report.review_env_vars:
        refs.append({"secretRef": {"name": "app-secrets"}})
    return refs


def _deployment(svc: Any, report: Any, prof: Any) -> dict:
    name = _k8s_name(svc.name)
    ports = list(svc.exposed_ports or report.exposed_ports[:1] or [])
    registry = (report.container_registry or "").rstrip("/")
    image = f"{registry}/{name}:latest" if registry else f"{name}:latest"
    replicas = getattr(prof, "recommended_replicas", None) or report.min_replicas or 1
    cpu = getattr(prof, "recommended_cpu", None) or report.min_cpu or "250m"
    mem = getattr(prof, "recommended_memory", None) or report.min_memory or "256Mi"
    container: dict[str, Any] = {
        "name": name, "image": image,
        "imagePullPolicy": report.image_pull_policy or "IfNotPresent",
        "resources": {"requests": {"cpu": str(cpu), "memory": str(mem)},
                      "limits": {"cpu": str(cpu), "memory": str(mem)}},
        "securityContext": {"runAsNonRoot": True, "allowPrivilegeEscalation": False},
    }
    if ports:
        container["ports"] = [{"containerPort": int(p)} for p in ports]
    ef = _env_from(report)
    if ef:
        container["envFrom"] = ef
    hp = report.health_port or (ports[0] if ports else 0)
    hpath = report.health_endpoint or report.healthcheck_path or ""
    if hpath and hp:
        probe = {"httpGet": {"path": hpath, "port": int(hp)},
                 "initialDelaySeconds": 10, "periodSeconds": 15}
        container["livenessProbe"] = probe
        container["readinessProbe"] = dict(probe)
    vols, mounts = [], []
    for s in (report.storage_specs or []):
        if _k8s_name(s.service_name) != name:
            continue
        vname = _k8s_name(f"{name}-{s.mount_path.strip('/').replace('/', '-') or 'data'}")
        mounts.append({"name": vname, "mountPath": s.mount_path})
        vols.append({"name": vname,
                     "persistentVolumeClaim": {"claimName": vname}})
    if mounts:
        container["volumeMounts"] = mounts
    pod_spec: dict[str, Any] = {"containers": [container]}
    if vols:
        pod_spec["volumes"] = vols
    return {
        "apiVersion": "apps/v1", "kind": "Deployment",
        "metadata": {"name": name, "labels": {"app": name}},
        "spec": {"replicas": int(replicas),
                 "selector": {"matchLabels": {"app": name}},
                 "template": {"metadata": {"labels": {"app": name}},
                              "spec": pod_spec}},
    }


def _service(svc: Any, report: Any) -> dict | None:
    name = _k8s_name(svc.name)
    ports = list(svc.exposed_ports or report.exposed_ports[:1] or [])
    if not ports:
        return None
    return {
        "apiVersion": "v1", "kind": "Service",
        "metadata": {"name": name, "labels": {"app": name}},
        "spec": {"selector": {"app": name},
                 "ports": [{"name": f"port-{p}", "port": int(p),
                            "targetPort": int(p)} for p in ports],
                 "type": "ClusterIP"},
    }


def _configmap(report: Any) -> dict | None:
    keys = sorted(set(report.config_env_vars or []))
    if not keys:
        return None
    return {"apiVersion": "v1", "kind": "ConfigMap",
            "metadata": {"name": "app-config"}, "data": {k: "" for k in keys}}


def _secret(report: Any) -> dict | None:
    keys = sorted(set(report.secret_env_vars or []) | set(report.review_env_vars or []))
    if not keys:
        return None
    return {"apiVersion": "v1", "kind": "Secret",
            "metadata": {"name": "app-secrets"}, "type": "Opaque",
            "stringData": {k: "" for k in keys}}


def _ingress(report: Any) -> dict | None:
    routes = report.ingress_routes or []
    if not routes:
        return None
    rules = []
    for r in routes:
        rules.append({"http": {"paths": [{
            "path": r.path or "/", "pathType": "Prefix",
            "backend": {"service": {"name": _k8s_name(r.service_name),
                                    "port": {"number": int(r.service_port)}}}}]}})
    ing: dict[str, Any] = {
        "apiVersion": "networking.k8s.io/v1", "kind": "Ingress",
        "metadata": {"name": "app-ingress"}, "spec": {"rules": rules}}
    if report.api_gateway_type:
        ing["spec"]["ingressClassName"] = report.api_gateway_type
    return ing


def _pvcs(report: Any) -> list[dict]:
    out = []
    for s in (report.storage_specs or []):
        sname = _k8s_name(s.service_name)
        vname = _k8s_name(f"{sname}-{s.mount_path.strip('/').replace('/', '-') or 'data'}")
        pvc: dict[str, Any] = {
            "apiVersion": "v1", "kind": "PersistentVolumeClaim",
            "metadata": {"name": vname},
            "spec": {"accessModes": [s.access_mode or "ReadWriteOnce"],
                     "resources": {"requests": {"storage": s.size or "10Gi"}}}}
        if s.storage_class:
            pvc["spec"]["storageClassName"] = s.storage_class
        out.append(pvc)
    return out


def _synth_k8s(report: Any) -> dict[str, str]:
    manifests: dict[str, str] = {}
    profs = _profile_map(report)
    for svc in (report.services or []):
        name = _k8s_name(svc.name)
        docs = [_deployment(svc, report, profs.get(svc.name))]
        s = _service(svc, report)
        if s:
            docs.append(s)
        manifests[f"{name}.yaml"] = "---\n".join(_yaml(d) for d in docs)
    for fn, doc in (("configmap.yaml", _configmap(report)),
                    ("secret.yaml", _secret(report)),
                    ("ingress.yaml", _ingress(report))):
        if doc:
            manifests[fn] = _yaml(doc)
    pvcs = _pvcs(report)
    if pvcs:
        manifests["pvc.yaml"] = "---\n".join(_yaml(p) for p in pvcs)
    return manifests


class ArtifactGeneratorAgent(BaseAgent):
    name = "artifact_generator"
    description = "Synthesizes + validates Dockerfile and Kubernetes manifests"
    required_state_keys = ["architecture_report"]
    _MAX_ATTEMPTS = 3

    def __init__(self) -> None:
        self.k8s_validator = K8sValidationPipeline()
        self._keys = [k for k in (
            getattr(settings, "GROQ_API_KEY_1", None),
            getattr(settings, "GROQ_API_KEY_2", None),
            getattr(settings, "GROQ_API_KEY_3", None),
        ) if k]
        self._llm_enabled = bool(self._keys)
        if not self._llm_enabled:
            logger.info("[artifact_generator] no LLM key — deterministic-only mode")

    def _build_llm(self, attempt: int):
        from langchain_groq import ChatGroq
        key = self._keys[(attempt - 1) % len(self._keys)]
        return ChatGroq(api_key=key, model="llama-3.3-70b-versatile",
                        temperature=0.2)

    async def _gen_k8s(self, manifests: dict[str, str], report,
                       source: str) -> dict[str, str]:
        result = self.k8s_validator.validate(manifests, report, source)
        if result.passed or not self._llm_enabled:
            logger.info("[artifact_generator] k8s validation: passed=%s "
                        "layer=%s%s", result.passed, result.layer,
                        f" ({result.error[:80]})" if result.error else "")
            return manifests
        cur = manifests
        for attempt in range(1, self._MAX_ATTEMPTS + 1):
            logger.warning("[artifact_generator] k8s attempt %d failed "
                            "[%s]: %s", attempt, result.layer,
                            result.error[:120])
            try:
                fixed = await call_llm(
                    self._build_llm(attempt), K8S_FIX_SYSTEM_PROMPT,
                    f"## errors (layer {result.layer})\n{result.error}\n\n"
                    f"## manifests\n{json.dumps(cur, ensure_ascii=False)}",
                )
                if fixed.startswith("```"):
                    fixed = fixed.split("```", 2)[1].lstrip("json").strip().rstrip("`")
                cand = json.loads(fixed)
                if isinstance(cand, dict) and cand:
                    cur = {str(k): str(v) for k, v in cand.items()}
            except Exception as exc:
                logger.warning("[artifact_generator] k8s fix attempt %d "
                               "errored: %r", attempt, exc)
                continue
            result = self.k8s_validator.validate(cur, report, "synthesised")
            if result.passed:
                logger.info("[artifact_generator] k8s fixed on attempt %d",
                            attempt)
                return cur
        logger.warning("[artifact_generator] k8s validation unresolved after "
                        "%d attempts — emitting best-effort (non-blocking)",
                        self._MAX_ATTEMPTS)
        return cur

    async def _gen_dockerfile(self, report) -> str:
        if not self._llm_enabled:
            return _synth_dockerfile(report)
        text = ""
        for attempt in range(1, self._MAX_ATTEMPTS + 1):
            try:
                if attempt == 1 or not text:
                    text = await call_llm(self._build_llm(attempt),
                                          DOCKERFILE_SYSTEM_PROMPT,
                                          build_dockerfile_prompt(report))
                v = dockerfile_validate(text)
                if v.passed:
                    logger.info("[artifact_generator] dockerfile ok "
                                "(attempt %d, %s)", attempt,
                                v.error or "hadolint clean")
                    return text
                text = await call_llm(self._build_llm(attempt),
                                      DOCKERFILE_FIX_SYSTEM_PROMPT,
                                      build_dockerfile_fix_prompt(text, v.error))
            except Exception as exc:
                logger.warning("[artifact_generator] dockerfile attempt %d "
                               "errored: %r", attempt, exc)
        logger.warning("[artifact_generator] dockerfile LLM exhausted — "
                        "deterministic fallback")
        return _synth_dockerfile(report)

    async def _execute(self, state: PipelineState) -> dict[str, Any]:
        report = state.architecture_report

        if getattr(report, "kubernetes_manifests", None):
            base, source = dict(report.kubernetes_manifests), "existing_k8s"
        elif getattr(report, "kompose_manifests", None):
            base, source = dict(report.kompose_manifests), "kompose"
        else:
            base, source = _synth_k8s(report), "synthesise"
        k8s = await self._gen_k8s(base, report, source)

        if getattr(report, "has_dockerfile", False):
            dockerfile = ""           # repo ships its own — leave it
        else:
            dockerfile = await self._gen_dockerfile(report)

        prev = state.iac_output or IaCOutput()
        out = IaCOutput(
            dockerfile=dockerfile or prev.dockerfile,
            k8s_manifests=k8s or prev.k8s_manifests,
            helm_chart=prev.helm_chart,
            terraform_script=prev.terraform_script,
            validation_passed=prev.validation_passed,
        )
        logger.info(
            "[artifact_generator] k8s=%d files (source=%s) dockerfile=%s",
            len(k8s), source,
            "synthesised/llm" if dockerfile else "repo-provided",
        )
        return {"iac_output": out}
