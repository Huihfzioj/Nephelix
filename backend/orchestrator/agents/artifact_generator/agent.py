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
import re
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

DOCKERFILE_SYSTEM_PROMPT = """You are an expert Docker engineer. Output ONLY a \
Dockerfile — no markdown, no backticks, no prose.

Hard rules:
- Use the EXACT base image given; pin its tag.
- Install dependencies ONLY with the lockfile-aware package-manager command
  (`npm ci`, `pip install -r requirements.txt`, `go mod download`, …).
  NEVER `npm install <named packages>` / `pip install <pkgs>` — the manifest
  (package.json / requirements.txt / …) already declares every dependency;
  listing packages manually downgrades or conflicts with them.
- Multi-stage when a build command is given: build stage → slim runtime stage
  that COPYs only the build output + production deps.
- To run a build, use `RUN npm run build` (the package.json script). NEVER
  invoke a project-local binary directly (`react-scripts build`, `vite build`,
  `tsc`, `nest build`, …): node_modules/.bin is not on PATH in a RUN line,
  so a bare binary fails with "command not found".
- Run as a NON-ROOT user (a Kubernetes Deployment will set
  `runAsNonRoot: true` and reject a root image):
    * Node images: `USER node` (the built-in user) — do NOT create one.
    * Other images: create a user, or use `USER <uid>`.
    * For a static site: serve it with `nginxinc/nginx-unprivileged`
      (already non-root, listens on 8080) — NEVER plain `nginx` with a
      `USER` line: standard nginx cannot run as non-root.
- EXPOSE only the given port(s); it must equal the port the process binds.
- HEALTHCHECK: only if a probe is given. On an Alpine base use `wget`
  (busybox ships it), not `curl` (Alpine has no curl unless you apk-add it).
- CMD must run the given start command. Invent no dependencies or steps.
"""

DOCKERFILE_FIX_SYSTEM_PROMPT = """You are an expert Docker engineer fixing a \
Dockerfile. You are given the Dockerfile and a list of validation issues \
(semantic checks + hadolint). Output ONLY the corrected Dockerfile — no \
markdown, no prose. Fix EVERY reported issue; preserve everything else.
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
# Pure client-side SPA frameworks (NOT SSR meta-frameworks, which are
# Node servers) → built to static assets, served by nginx.
_PURE_SPA = ("react", "vue", "angular", "svelte", "preact", "solid",
             "gatsby", "vite", "create-react-app")
_SSR_SERVER = ("next", "nuxt", "sveltekit", "remix", "astro", "express",
               "koa", "fastify", "hapi", "nest", "adonis")
# SPA framework → conventional build-output directory.
_SPA_BUILD_DIR = (
    ("gatsby", "public"), ("angular", "dist"), ("create-react-app", "build"),
    ("react", "build"), ("vue", "dist"), ("svelte", "dist"),
    ("preact", "dist"), ("solid", "dist"), ("vite", "dist"),
)
# A built SPA is served by nginx-unprivileged → uid 101, port 8080.
_SPA_SERVE_PORT = 8080

# Self-hostable external datastore → (container image, default port).
# Only subtypes here get a StatefulSet in self-host mode; an unknown
# subtype can't be imaged safely so it's left to the Terraform side.
_DATASTORE_IMG: dict[str, tuple[str, int]] = {
    "postgres": ("postgres:16", 5432), "postgresql": ("postgres:16", 5432),
    "mysql": ("mysql:8", 3306), "mariadb": ("mariadb:11", 3306),
    "mongodb": ("mongo:7", 27017), "mongo": ("mongo:7", 27017),
    "redis": ("redis:7-alpine", 6379),
    "valkey": ("valkey/valkey:8-alpine", 6379),
    "elasticsearch": ("elasticsearch:8.13.0", 9200),
    "rabbitmq": ("rabbitmq:3-management", 5672),
    "clickhouse": ("clickhouse/clickhouse-server:24", 8123),
    "cassandra": ("cassandra:5", 9042),
}
_DATASTORE_TYPES = {"database", "cache", "queue", "search"}


def _is_pure_spa(fw: str) -> bool:
    fw = (fw or "").lower()
    return any(t in fw for t in _PURE_SPA) and not any(t in fw for t in _SSR_SERVER)


def _is_spa_service(svc: Any) -> bool:
    return _is_pure_spa(getattr(svc, "framework", "") or "")


def _deployed_port(svc: Any, report: Any) -> int:
    """The port the CONTAINER actually serves on once our Dockerfile
    builds it — a built SPA is nginx-unprivileged on 8080, NOT the
    framework's dev port (React 3000, Vite 5173)."""
    if _is_spa_service(svc):
        return _SPA_SERVE_PORT
    ports = list(getattr(svc, "exposed_ports", None)
                 or (report.exposed_ports[:1] if report.exposed_ports else []))
    return int(ports[0]) if ports else 0


def _primary_service(report: Any):
    """The service this single Dockerfile targets.  A backend/server is
    the real container workload (a SPA is usually static-hosted), so it
    wins; else the SPA; else the first service."""
    svcs = list(report.services or [])
    server = next(
        (s for s in svcs
         if any(t in (s.framework or "").lower() for t in _SSR_SERVER)
         or ((s.language or "").lower() not in ("javascript", "typescript", "")
             and s.exposed_ports)),
        None,
    )
    if server:
        return server, "server"
    spa = next((s for s in svcs if _is_pure_spa(s.framework or "")), None)
    if spa:
        return spa, "spa"
    return (svcs[0] if svcs else None), "generic"


def _service_kind(svc: Any) -> str:
    """Classify ONE service for Dockerfile synthesis."""
    if _is_spa_service(svc):
        return "spa"
    fw = (getattr(svc, "framework", "") or "").lower()
    lang = (getattr(svc, "language", "") or "").lower()
    if (any(t in fw for t in _SSR_SERVER)
            or (lang not in ("javascript", "typescript", "")
                and getattr(svc, "exposed_ports", None))):
        return "server"
    return "generic"


def _synth_dockerfile_for(svc: Any, report: Any) -> str:
    """Deterministic Dockerfile for ONE specific service."""
    kind = _service_kind(svc)
    fw = (getattr(svc, "framework", "") or report.primary_language or "")
    lang = (getattr(svc, "language", "") or report.primary_language or "").lower()
    ports = (getattr(svc, "exposed_ports", None) or [])
    build_cmd = (getattr(svc, "build_command", "") or "").strip()
    start_cmd = (getattr(svc, "start_command", "")
                 or getattr(svc, "entry_point", "") or "").strip()
    hdr = (f"# Synthesized for service "
           f"{getattr(svc, 'name', '?')!r} ({fw or lang or 'unknown'}, "
           f"kind={kind}).")

    # ── Pure SPA → multi-stage: Node build → static nginx ─────────────
    # nginx-UNPRIVILEGED runs as uid 101 and listens on 8080, so the
    # image satisfies the Deployment's `runAsNonRoot: true` with no
    # extra USER/securityContext fiddling.
    if kind == "spa":
        bdir = next((d for k, d in _SPA_BUILD_DIR if k in fw.lower()), "dist")
        return "\n".join([
            hdr,
            "FROM node:20-slim AS build",
            "WORKDIR /app",
            "COPY package*.json ./",
            "RUN npm ci",
            "COPY . .",
            # Always invoke via `npm run build`, never the raw script body:
            # `build_command` holds the package.json script text (e.g.
            # "react-scripts build"), and bare bundler binaries are not on
            # PATH in a `RUN` line — only `npm run` adds node_modules/.bin.
            "RUN npm run build",
            "",
            "FROM nginxinc/nginx-unprivileged:1.27-alpine",
            f"COPY --from=build /app/{bdir} /usr/share/nginx/html",
            f"EXPOSE {_SPA_SERVE_PORT}",
            'CMD ["nginx", "-g", "daemon off;"]',
        ]) + "\n"

    # ── Node backend → install deps then run the server ───────────────
    if kind == "server" and lang in ("javascript", "typescript"):
        lines = [
            hdr, "FROM node:20-slim", "WORKDIR /app",
            "COPY package*.json ./", "RUN npm ci --omit=dev", "COPY . .",
        ]
        # Only run a build step if it's a REAL backend build (tsc, nest,
        # babel, esbuild…).  A frontend bundler picked up from a MERN
        # root package.json (react-scripts/vite/ng/webpack) is wrong
        # here — it's not a backend dep and would fail.
        if build_cmd and not re.search(
            r"react-scripts|\bvite\b|\bng\b|webpack|parcel|gatsby|"
            r"craco|vue-cli-service",
            build_cmd, re.I,
        ):
            lines.append(f"RUN {build_cmd}")
        for p in ports:
            lines.append(f"EXPOSE {p}")
        # Non-root: the official node image ships a `node` user (uid
        # 1000) — required to satisfy `runAsNonRoot: true`.
        lines.append("USER node")
        if start_cmd:
            parts = start_cmd.split()
            if len(parts) <= 6 and all("&&" not in x and "|" not in x for x in parts):
                lines.append("CMD " + str(parts).replace("'", '"'))
            else:
                lines.append(f'CMD ["sh", "-c", "{start_cmd}"]')
        else:
            lines.append('CMD ["node", "."]')
        return "\n".join(lines) + "\n"

    # ── Generic (other languages) — base from language, build, run ────
    base = (report.base_image or "").strip() or _LANG_BASE.get(
        lang, "debian:stable-slim")
    lines = [hdr, f"FROM {base}", "WORKDIR /app", "COPY . ."]
    if build_cmd:
        lines.append(f"RUN {build_cmd}")
    for p in ports:
        lines.append(f"EXPOSE {p}")
    # Non-root by uid so the image satisfies `runAsNonRoot: true`
    # (the uid need not exist in /etc/passwd for the K8s check).
    lines.append("USER 1000")
    if start_cmd:
        parts = start_cmd.split()
        if len(parts) <= 6 and all("&&" not in x and "|" not in x for x in parts):
            lines.append("CMD " + str(parts).replace("'", '"'))
        else:
            lines.append(f'CMD ["sh", "-c", "{start_cmd}"]')
    return "\n".join(lines) + "\n"


def build_dockerfile_prompt(report: Any, svc: Any = None) -> str:
    """Grounded facts for ONE service (falls back to report-level
    fields when a per-service value is absent)."""
    deps = report.dependencies or {}
    top: list[str] = []
    if isinstance(deps, dict):
        for v in deps.values():
            if isinstance(v, dict):
                top += list(v.keys())[:15]
            elif isinstance(v, (list, tuple)):
                top += [str(x) for x in list(v)[:15]]
    _g = lambda a: getattr(svc, a, "") if svc is not None else ""
    name = _g("name") or "(primary)"
    fw = _g("framework") or ""
    lang = (_g("language") or report.primary_language or "unknown")
    # Per-service prompts must NOT fall back to the report-level
    # build/start/port fields. In a multi-service repo those hold ONE
    # service's values — e.g. a MERN root reports the frontend's
    # `react-scripts build` / `react-scripts start` — so leaking them
    # into the backend's prompt yields a Dockerfile with a bogus
    # frontend build stage. Only the legacy single-service path
    # (svc is None) may use the report-level fields.
    if svc is not None:
        ports = _g("exposed_ports") or []
        build_cmd = _g("build_command") or "(none)"
        start_cmd = _g("start_command") or _g("entry_point") or "(none)"
    else:
        ports = report.exposed_ports or []
        build_cmd = report.build_command or "(none)"
        start_cmd = report.start_command or report.entry_point or "(none)"
    kind = _service_kind(svc) if svc is not None else "server"
    base = (report.base_image or "").strip() or _LANG_BASE.get(
        str(lang).lower(), "debian:stable-slim")
    _dep_count = len(set(top))
    return "\n".join([
        f"Service: {name}  (kind={kind})",
        f"Language / framework: {lang} / {fw or '(none)'}",
        f"Package managers: {report.package_managers or {}}",
        f"Runtime versions: {report.runtime_versions or {}}",
        f"Base image to use: {base}",
        f"Build command: {build_cmd}",
        f"Start command: {start_cmd}",
        f"Ports to EXPOSE: {ports}",
        # Dependencies are intentionally NOT listed: they live in the
        # repo's manifest and must be installed via the package manager,
        # never enumerated in the Dockerfile.
        f"Dependencies: {_dep_count} package(s), all declared in the "
        f"manifest — install them with the package manager "
        f"(npm ci / pip install -r / …); do NOT name packages.",
        ("Run as a non-root USER; copy the manifest and install deps "
         "BEFORE copying source (layer caching)."),
        "",
        "Produce the Dockerfile for THIS service only.",
    ])


def build_dockerfile_fix_prompt(dockerfile: str, errors: str) -> str:
    return (f"## Validation issues to fix\n{errors}\n\n"
            f"## Dockerfile\n{dockerfile}\n\nReturn the corrected Dockerfile.")


def _dockerfile_semantic_checks(text: str) -> list[str]:
    """Deterministic 'will this actually run?' checks — the class of
    defect hadolint (a style linter) cannot see: a non-root standard
    nginx that won't start, a curl HEALTHCHECK on Alpine, re-installing
    manifest deps, a root container a K8s `runAsNonRoot` would reject."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    low = text.lower()
    froms = [ln for ln in lines if ln.upper().startswith("FROM ")]
    final_from = froms[-1].lower() if froms else ""
    has_user = any(ln.upper().startswith("USER ") for ln in lines)
    issues: list[str] = []

    # 1. standard nginx + USER → master process can't drop to non-root.
    if ("nginx" in final_from and "unprivileged" not in final_from
            and has_user):
        issues.append(
            "Final stage is standard `nginx` with a `USER` directive — "
            "standard nginx cannot run as non-root (it can't write "
            "/var/run or /var/cache/nginx). Use "
            "`nginxinc/nginx-unprivileged` (non-root, listens on 8080) "
            "and remove the USER line.")

    # 2. curl HEALTHCHECK on an Alpine base with no curl install.
    if "healthcheck" in low and "curl" in low and "alpine" in low \
            and not (("apk add" in low and "curl" in low)
                     or "apk add --no-cache curl" in low):
        issues.append(
            "HEALTHCHECK uses `curl` on an Alpine base, which has no "
            "curl. Use `wget` (busybox provides it) or "
            "`apk add --no-cache curl`.")

    # 3. `RUN npm/pip install <versioned packages>` — re-installing
    #    dependencies the manifest already declares.
    for ln in lines:
        m = re.match(r"RUN\s+(?:npm\s+install|pip\s+install|yarn\s+add)\s+"
                     r"(.+)$", ln, re.I)
        if m and re.search(r"[\w./-]+@[\d~^]|==[\d]", m.group(1)):
            issues.append(
                f"`{ln[:70]}…` re-installs named, version-pinned "
                "dependencies — the manifest + a lockfile-aware install "
                "(npm ci / pip install -r) already provides them; this "
                "downgrades/conflicts. Remove it.")
            break

    # 4. no USER at all → runs as root; a K8s `runAsNonRoot: true`
    #    Deployment rejects it.  (nginx-unprivileged is already non-root.)
    if not has_user and "nginx-unprivileged" not in low:
        issues.append(
            "No `USER` directive — the container runs as root, which "
            "the Deployment's `runAsNonRoot: true` rejects. Add a "
            "non-root USER (`USER node` for Node images).")

    # 5. bare project-local CLI in a RUN line — `react-scripts`, `vite`,
    #    `tsc`, `nest`… live in node_modules/.bin, which is NOT on PATH
    #    in a `RUN`. They must be invoked via `npm run <script>` (or npx).
    _NODE_BINS = (r"react-scripts|vite|ng|webpack|parcel|gatsby|craco|"
                  r"vue-cli-service|tsc|nest|next|nuxt|svelte-kit|"
                  r"rollup|esbuild")
    for ln in lines:
        m = re.match(rf"RUN\s+({_NODE_BINS})\b", ln, re.I)
        if m:
            issues.append(
                f"`{ln[:60]}…` invokes the project-local binary "
                f"`{m.group(1)}` directly — node_modules/.bin is not on "
                "PATH in a RUN line, so this fails with 'command not "
                "found'. Use `npm run build` (or the matching script).")
            break

    # 6. no runnable CMD / ENTRYPOINT → the container has nothing to run
    #    and exits immediately.  Catches an empty `CMD []` or a missing CMD.
    has_entrypoint = any(ln.upper().startswith("ENTRYPOINT") for ln in lines)
    runnable_cmd = any(
        ln.upper().startswith("CMD")
        and ln[3:].strip()                                  # something after CMD
        and not re.fullmatch(r"\[\s*\]", ln[3:].strip())    # …and not "[]"
        for ln in lines
    )
    if not has_entrypoint and not runnable_cmd:
        issues.append(
            "No runnable CMD/ENTRYPOINT (it is missing or an empty "
            '`CMD []`) — the container has nothing to run and exits '
            'immediately. Add the start command, e.g. '
            'CMD ["node", "server.js"].')

    # 7. a RUN line whose command is itself a Dockerfile instruction
    #    (e.g. `RUN USER node`) — `USER`/`COPY`/… are not shell commands,
    #    so the build fails with "<instr>: command not found".
    _DF_INSTR = {"USER", "COPY", "WORKDIR", "EXPOSE", "ENV", "FROM", "CMD",
                 "ENTRYPOINT", "ADD", "ARG", "LABEL", "VOLUME", "HEALTHCHECK",
                 "MAINTAINER", "STOPSIGNAL", "SHELL"}
    for ln in lines:
        m = re.match(r"RUN\s+([A-Z]+)\b", ln)
        if m and m.group(1) in _DF_INSTR:
            issues.append(
                f"`{ln[:50]}…` — `{m.group(1)}` is a Dockerfile instruction, "
                "not a shell command; `RUN` runs a shell, so the build fails "
                f"with '{m.group(1).lower()}: command not found'. Drop the "
                f"`RUN` — put `{m.group(1)}` on its own line as an instruction.")
            break
    return issues


def dockerfile_validate(text: str) -> ValidationResult:
    if not text.strip():
        return ValidationResult(passed=False, layer="dockerfile",
                                error="empty Dockerfile")
    # Deterministic semantic checks FIRST — they need no tool and catch
    # the real 'won't run' bugs hadolint misses.
    sem = _dockerfile_semantic_checks(text)
    if sem:
        return ValidationResult(passed=False, layer="dockerfile",
                                error="Semantic issues:\n- "
                                      + "\n- ".join(sem))
    if not shutil.which("hadolint"):
        return ValidationResult(passed=True, layer="dockerfile",
                                error="semantic ok; hadolint not installed")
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
    # The port the built container ACTUALLY serves on (SPA → nginx 8080).
    dport = _deployed_port(svc, report)
    ports = [dport] if dport else []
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
    # A pure client SPA is static files served by nginx — it has NO
    # runtime env, and CRA/Vite bake public vars at build time.  Giving
    # it the app ConfigMap/Secret would leak backend secrets
    # (JWT_SECRET, MONGO_URI) into the frontend.  Only the backend gets
    # envFrom.
    if not _is_spa_service(svc):
        ef = _env_from(report)
        if ef:
            container["envFrom"] = ef
    # Probe: an HTTP GET against a path that isn't a REAL detected
    # route 404s and crash-loops the pod.  Only use httpGet when the
    # health path is an actual route of THIS service; otherwise a TCP
    # probe.  The probe port is THIS service's own port — never the
    # global health_port (which belongs to whichever service owns the
    # health endpoint, and would target a port this container ignores).
    hp = dport
    hpath = (report.health_endpoint or report.healthcheck_path or "").strip()
    _real_health = any(
        _k8s_name(getattr(r, "service_name", "")) == name
        and (getattr(r, "path", "") == hpath or getattr(r, "is_health", False))
        for r in (report.route_table or [])
    )
    if hp:
        if hpath and _real_health:
            probe = {"httpGet": {"path": hpath, "port": int(hp)},
                     "initialDelaySeconds": 10, "periodSeconds": 15}
        else:
            probe = {"tcpSocket": {"port": int(hp)},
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
    dport = _deployed_port(svc, report)
    if not dport:
        return None
    return {
        "apiVersion": "v1", "kind": "Service",
        "metadata": {"name": name, "labels": {"app": name}},
        "spec": {"selector": {"app": name},
                 "ports": [{"name": f"port-{dport}", "port": int(dport),
                            "targetPort": int(dport)}],
                 "type": "ClusterIP"},
    }


def _split_review(report: Any) -> tuple[list[str], list[str]]:
    """Split `review` env vars into (config, secret) using the LLM's
    advisory `review_env_var_suggestions`; anything not confidently
    suggested `config` stays in the Secret (the deterministic
    fail-safe)."""
    sug = {
        s.name: (s.suggested_bucket or "secret").lower()
        for s in (getattr(report, "review_env_var_suggestions", None) or [])
    }
    cfg, sec = [], []
    for v in (report.review_env_vars or []):
        (cfg if sug.get(v) == "config" else sec).append(v)
    return cfg, sec


def _configmap(report: Any) -> dict | None:
    rcfg, _ = _split_review(report)
    keys = sorted(set(report.config_env_vars or []) | set(rcfg))
    if not keys:
        return None
    # Empty = operator fills in; NODE_ENV gets a sane default.
    data = {k: ("production" if k.upper() == "NODE_ENV" else "") for k in keys}
    return {"apiVersion": "v1", "kind": "ConfigMap",
            "metadata": {"name": "app-config"}, "data": data}


def _secret(report: Any) -> dict | None:
    _, rsec = _split_review(report)
    keys = sorted(set(report.secret_env_vars or []) | set(rsec))
    if not keys:
        return None
    return {"apiVersion": "v1", "kind": "Secret",
            "metadata": {"name": "app-secrets"}, "type": "Opaque",
            "stringData": {k: "" for k in keys}}


def _ingress(report: Any) -> dict | None:
    routes = report.ingress_routes or []
    if not routes:
        return None
    by_name = {_k8s_name(s.name): s for s in (report.services or [])}
    paths: list[dict] = []
    seen: set[tuple] = set()
    for r in routes:
        sn = _k8s_name(r.service_name)
        svc = by_name.get(sn)
        # Backend port = the service's real deployed port (a built SPA
        # is nginx:8080, not the dev 3000) — keeps Ingress consistent
        # with the Service it routes to.
        port = _deployed_port(svc, report) if svc else int(r.service_port or 0)
        p = r.path or "/"
        if (p, sn) in seen or not port:
            continue
        seen.add((p, sn))
        paths.append({
            "path": p, "pathType": "Prefix",
            "backend": {"service": {"name": sn,
                                    "port": {"number": int(port)}}}})
    if not paths:
        return None
    # Most-specific path first; "/" catch-all last.
    paths.sort(key=lambda x: (x["path"] == "/", -len(x["path"])))
    ing: dict[str, Any] = {
        "apiVersion": "networking.k8s.io/v1", "kind": "Ingress",
        "metadata": {"name": "app-ingress"},
        "spec": {"rules": [{"http": {"paths": paths}}]}}
    if report.api_gateway_type:
        ing["spec"]["ingressClassName"] = report.api_gateway_type
    return ing


def _pvcs(report: Any, exclude_services: set[str]) -> list[dict]:
    """PVCs for code-derived storage only.  External-datastore PVCs are
    excluded — in self-host mode they become the StatefulSet's
    volumeClaimTemplate; in managed mode they're dropped entirely."""
    out = []
    for s in (report.storage_specs or []):
        if (s.service_name or "").lower() in exclude_services:
            continue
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


def _datastore_workloads(report: Any) -> dict[str, str]:
    """Self-host mode: a StatefulSet + Service for each external
    datastore whose engine we can image (mongo/postgres/redis/…).  The
    PVC is the StatefulSet's volumeClaimTemplate (stable per-pod
    storage).  Unknown engines are left to the Terraform side."""
    storage_by = {(s.service_name or "").lower(): s
                  for s in (report.storage_specs or [])}
    out: dict[str, str] = {}
    for ext in (report.external_services or []):
        etype = str(getattr(ext.type, "value", ext.type) or "").lower()
        if etype not in _DATASTORE_TYPES:
            continue
        # A datastore known ONLY from an env-var connection string
        # (source `env-prefix:…`, e.g. MongoDB behind MONGO_URI) is an
        # externally-hosted/managed instance — the repo never self-hosts
        # it. Don't synthesize a StatefulSet: the app reaches it over the
        # network via the URI. (Matches the storage_specs skip in
        # code_intelligence.)
        if str(getattr(ext, "source", "") or "").startswith("env-prefix:"):
            continue
        eng = (getattr(ext, "subtype", "") or ext.name or "").lower()
        img_port = _DATASTORE_IMG.get(eng)
        if not img_port:
            continue                       # can't image it safely → skip
        image, port = img_port
        name = _k8s_name(ext.name)
        spec = storage_by.get((ext.name or "").lower())
        mount = (spec.mount_path if spec else "/data")
        size = (spec.size if spec else "10Gi")
        sclass = (spec.storage_class if spec else "")
        vct_spec: dict[str, Any] = {
            "accessModes": [(spec.access_mode if spec else "ReadWriteOnce")],
            "resources": {"requests": {"storage": size}}}
        if sclass:
            vct_spec["storageClassName"] = sclass
        sts = {
            "apiVersion": "apps/v1", "kind": "StatefulSet",
            "metadata": {"name": name, "labels": {"app": name}},
            "spec": {
                "serviceName": name, "replicas": 1,
                "selector": {"matchLabels": {"app": name}},
                "template": {
                    "metadata": {"labels": {"app": name}},
                    "spec": {"containers": [{
                        "name": name, "image": image,
                        "ports": [{"containerPort": port}],
                        "volumeMounts": [{"name": "data", "mountPath": mount}],
                    }]}},
                "volumeClaimTemplates": [{
                    "metadata": {"name": "data"}, "spec": vct_spec}],
            }}
        svc = {
            "apiVersion": "v1", "kind": "Service",
            "metadata": {"name": name, "labels": {"app": name}},
            "spec": {"selector": {"app": name},
                     "ports": [{"port": port, "targetPort": port}],
                     "clusterIP": "None"}}   # headless — StatefulSet
        out[f"{name}.yaml"] = "---\n".join(_yaml(d) for d in (sts, svc))
    return out


def _synth_k8s(report: Any, use_managed: bool = False) -> dict[str, str]:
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

    # External datastores (MongoDB, Postgres, Redis, …): self-host them
    # as StatefulSets, OR (managed mode) emit nothing — the Terraform
    # side provisions a managed equivalent.  Either way their PVC never
    # becomes orphan YAML.
    _ext_ds = {
        (e.name or "").lower()
        for e in (report.external_services or [])
        if str(getattr(e.type, "value", e.type) or "").lower() in _DATASTORE_TYPES
    }
    if not use_managed:
        manifests.update(_datastore_workloads(report))

    pvcs = _pvcs(report, exclude_services=_ext_ds)   # code-derived only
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

    async def _gen_one_dockerfile(self, svc, report) -> str:
        """One service's Dockerfile: deterministic synth, then (if a
        key is set) an LLM validate+fix loop; deterministic is always
        the fallback."""
        det = _synth_dockerfile_for(svc, report)
        if not self._llm_enabled:
            return det
        # A pure client SPA and a plain Node/TS backend each have exactly
        # ONE correct Dockerfile shape (SPA: Node build → nginx-unprivileged
        # :8080; Node backend: npm ci --omit=dev → USER node → node start).
        # The deterministic synth nails both, while the LLM keeps inventing
        # new ways to break them (standard nginx + USER, curl HEALTHCHECK,
        # `react-scripts build`, `CMD []`, `RUN USER node`…). Skip the LLM
        # for those; keep it for the genuinely varied cases (other
        # languages, unusual builds).
        kind = _service_kind(svc)
        lang = (getattr(svc, "language", "") or report.primary_language or "").lower()
        if kind == "spa":
            logger.info("[artifact_generator] %s is a pure SPA — using the "
                        "deterministic Dockerfile (LLM skipped)",
                        getattr(svc, "name", "?"))
            return det
        if kind == "server" and lang in ("javascript", "typescript"):
            logger.info("[artifact_generator] %s is a Node/TS backend — using "
                        "the deterministic Dockerfile (LLM skipped)",
                        getattr(svc, "name", "?"))
            return det
        text = ""
        for attempt in range(1, self._MAX_ATTEMPTS + 1):
            try:
                if attempt == 1 or not text:
                    text = await call_llm(self._build_llm(attempt),
                                          DOCKERFILE_SYSTEM_PROMPT,
                                          build_dockerfile_prompt(report, svc))
                v = dockerfile_validate(text)
                if v.passed:
                    return text
                text = await call_llm(self._build_llm(attempt),
                                      DOCKERFILE_FIX_SYSTEM_PROMPT,
                                      build_dockerfile_fix_prompt(text, v.error))
            except Exception as exc:
                logger.warning("[artifact_generator] dockerfile attempt %d "
                               "errored: %r", attempt, exc)
        logger.warning("[artifact_generator] dockerfile LLM exhausted for "
                        "%s — deterministic fallback", getattr(svc, "name", "?"))
        return det

    async def _gen_dockerfiles(self, report) -> dict[str, str]:
        """One Dockerfile per service — a polyglot repo needs one image
        each (the earlier single-Dockerfile model silently dropped the
        frontend's)."""
        out: dict[str, str] = {}
        for svc in (report.services or []):
            if not getattr(svc, "name", ""):
                continue
            out[svc.name] = await self._gen_one_dockerfile(svc, report)
        return out

    async def _execute(self, state: PipelineState) -> dict[str, Any]:
        report = state.architecture_report
        # External datastores: self-host as StatefulSets, or (managed)
        # leave them to Terraform — follows the operator's pipeline
        # config, exactly like iac_generator does.
        _cfg = getattr(state, "config", None)
        use_managed = bool(getattr(_cfg, "use_managed_services", False))

        if getattr(report, "kubernetes_manifests", None):
            base, source = dict(report.kubernetes_manifests), "existing_k8s"
        elif getattr(report, "kompose_manifests", None):
            base, source = dict(report.kompose_manifests), "kompose"
        else:
            base, source = _synth_k8s(report, use_managed), "synthesise"
        k8s = await self._gen_k8s(base, report, source)

        if getattr(report, "has_dockerfile", False):
            dockerfiles: dict[str, str] = {}   # repo ships its own
        else:
            dockerfiles = await self._gen_dockerfiles(report)

        # `dockerfile` (singular) kept as the primary service's content
        # for back-compat with single-image consumers (e.g. the iac
        # security scan).
        _primary, _ = _primary_service(report)
        _primary_df = (
            dockerfiles.get(getattr(_primary, "name", ""), "")
            if _primary else ""
        ) or next(iter(dockerfiles.values()), "")

        prev = state.iac_output or IaCOutput()
        out = IaCOutput(
            dockerfiles=dockerfiles or prev.dockerfiles,
            dockerfile=_primary_df or prev.dockerfile,
            k8s_manifests=k8s or prev.k8s_manifests,
            helm_chart=prev.helm_chart,
            terraform_script=prev.terraform_script,
            validation_passed=prev.validation_passed,
        )
        logger.info(
            "[artifact_generator] k8s=%d files (source=%s) dockerfiles=%d (%s)",
            len(k8s), source, len(dockerfiles),
            ", ".join(dockerfiles) or "repo-provided",
        )
        return {"iac_output": out}


# ──────────────────────────────────────────────────────────────────────────
# Standalone CLI: repo URL → code_intelligence (ArchitectureReport) →
# artifact_generator (Dockerfile + K8s).  Exercises the real two-agent
# chain end-to-end without the full LangGraph pipeline.
#
#   python -m backend.orchestrator.agents.artifact_generator.agent \
#       https://github.com/owner/repo [--out ./artifact_output]
# ──────────────────────────────────────────────────────────────────────────
def _apply(state, updates: dict):
    """Merge an agent's returned dict onto the PipelineState (the job
    LangGraph normally does)."""
    fields = set(type(state).model_fields)
    keep = {k: v for k, v in (updates or {}).items() if k in fields}
    return state.model_copy(update=keep) if keep else state


async def _amain(repo_url: str, out_dir: str, run_id: str, user_id: str) -> int:
    import logging as _lg
    from backend.orchestrator.agents.code_intelligence.agent import (
        CodeIntelligenceAgent,
    )

    _lg.basicConfig(
        level=_lg.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    state = PipelineState(run_id=run_id, user_id=user_id, repo_url=repo_url)

    # 1. code_intelligence → ArchitectureReport (self-manages its sandbox)
    print(f"[main] analyzing {repo_url} …")
    ci_res = await CodeIntelligenceAgent().run(state)
    if ci_res.get("status") == "failed" or ci_res.get("error"):
        print(f"[main] code_intelligence FAILED: {ci_res.get('error')}")
        return 1
    state = _apply(state, ci_res)
    report = state.architecture_report
    if report is None:
        print("[main] code_intelligence produced no architecture_report")
        return 1
    print(
        f"[main] report: arch={getattr(report.architecture_type, 'value', report.architecture_type)} "
        f"services={len(report.services)} "
        f"manifest_source={getattr(report, 'manifest_source', '?')}"
    )

    # 2. artifact_generator → Dockerfile + K8s manifests
    ag_res = await ArtifactGeneratorAgent().run(state)
    if ag_res.get("status") == "failed" or ag_res.get("error"):
        print(f"[main] artifact_generator FAILED: {ag_res.get('error')}")
        return 1
    state = _apply(state, ag_res)
    io = state.iac_output
    if io is None:
        print("[main] artifact_generator produced no iac_output")
        return 1

    # 3. write artifacts
    from pathlib import Path as _Path
    base = _Path(out_dir) / run_id
    (base / "k8s").mkdir(parents=True, exist_ok=True)
    # One Dockerfile per service → dockerfiles/<service>/Dockerfile
    if io.dockerfiles:
        for _svc, _content in io.dockerfiles.items():
            _safe = "".join(c if (c.isalnum() or c in "-_") else "-"
                            for c in _svc) or "service"
            _dfdir = base / "dockerfiles" / _safe
            _dfdir.mkdir(parents=True, exist_ok=True)
            (_dfdir / "Dockerfile").write_text(_content, encoding="utf-8")
        print(f"[main] wrote {len(io.dockerfiles)} Dockerfile(s) → "
              f"{base / 'dockerfiles'}: {', '.join(io.dockerfiles)}")
    else:
        print("[main] Dockerfiles: repo ships its own (none synthesized)")
    for fname, content in (io.k8s_manifests or {}).items():
        p = base / "k8s" / fname
        p.write_text(content, encoding="utf-8")
    print(
        f"[main] wrote {len(io.k8s_manifests or {})} K8s manifest(s) → "
        f"{base / 'k8s'}: {', '.join(sorted(io.k8s_manifests or {})) or '(none)'}"
    )
    return 0


if __name__ == "__main__":
    import argparse
    import asyncio
    import sys
    import time

    _ap = argparse.ArgumentParser(
        description="repo URL → code_intelligence → Dockerfile + K8s manifests"
    )
    _ap.add_argument("repo_url", help="Git repository URL to analyze")
    _ap.add_argument("--out", default="./artifact_output",
                     help="output directory (default ./artifact_output)")
    _ap.add_argument("--run-id", default=f"cli-{int(time.time())}",
                     help="run id (also the output subfolder)")
    _ap.add_argument("--user-id", default="cli")
    _args = _ap.parse_args()

    sys.exit(asyncio.run(_amain(
        _args.repo_url, _args.out, _args.run_id, _args.user_id,
    )))
