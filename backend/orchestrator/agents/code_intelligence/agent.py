import base64
import contextlib
import gzip
import zlib
import os
import datetime
from pathlib import Path
from typing import Any
from backend.orchestrator.agents.base import BaseAgent
from backend.shared.schemas.pipeline_state import PipelineState, ArchitectureReport, ArchitectureType, ServiceEdge
import logging
from uuid import uuid4
import re
import json
import asyncio
from backend.shared.config import settings
from backend.vcs_adapter.base import BaseVCSAdapter
from backend.vcs_adapter.github import GitHubAdapter
from backend.orchestrator.agents.code_intelligence.tools import build_tools
import yaml

ARCH_MAP = {
    "monolith":      ArchitectureType.MONOLITH,
    "microservices": ArchitectureType.MICROSERVICES,
    "serverless":    ArchitectureType.SERVERLESS,
    "static":        ArchitectureType.STATIC,
    "unknown":       ArchitectureType.UNKNOWN
}

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)

# Tools whose output forms the authoritative structural skeleton (ground truth).
# They are run deterministically before the LLM and must NOT be re-run by the LLM.
STRUCTURAL_PREFETCH_TOOLS = {
    "discover_services",
    "extract_service_definitions",
    "extract_external_services",
    "analyze_inter_service_communication",
}

# Tools that produce advisory/analysis data (also pre-run, also excluded from LLM tool list).
ANALYSIS_PREFETCH_TOOLS = {
    "get_dependencies",
    "analyze_concurrency_patterns",
    "analyze_database_patterns",
    "analyze_io_patterns",
    "analyze_state_management",
    "analyze_memory_cpu_characteristics",
    "analyze_storage_requirements",
}

DETERMINISTIC_PREFETCH_TOOLS = STRUCTURAL_PREFETCH_TOOLS | ANALYSIS_PREFETCH_TOOLS


# Dev/build/lint/test/type tooling that routinely shows up in `dead_deps`
# (declared but never imported by app code) yet is irrelevant to the
# runtime image and the later Dockerfile/K8s/Terraform stages.  Stripping
# it keeps `dead_deps` a lean, meaningful image-slimming signal instead of
# a list dominated by toolchain noise.  Matched by exact name or prefix.
_DEAD_DEP_TOOLING_EXACT = {
    "eslint", "eslint-config-next", "prettier", "postcss", "autoprefixer",
    "tailwindcss", "typescript", "ts-node", "tsx", "nodemon", "concurrently",
    "rimraf", "husky", "lint-staged", "webpack", "vite", "rollup", "esbuild",
    "babel", "jest", "vitest", "mocha", "chai", "cypress", "playwright",
    "@playwright/test", "supertest", "ava", "karma", "jasmine", "nyc",
    "aws-cdk", "constructs", "@aws-amplify/backend-cli",
    "react-dom",  # false-positive: used internally by frameworks
}
_DEAD_DEP_TOOLING_PREFIXES = (
    "@types/", "@testing-library/", "@babel/", "@eslint/",
    "eslint-plugin-", "eslint-config-", "@typescript-eslint/",
    "jest-", "babel-", "@jest/", "@vitest/",
)


def _filter_dead_deps(deps: "list | tuple | set") -> list[str]:
    """Drop dev/build/lint/test tooling from a `dead_deps` list.  Pure,
    deterministic, order-preserving."""
    out: list[str] = []
    for d in deps or []:
        name = str(d).strip()
        if not name:
            continue
        nl = name.lower()
        if nl in _DEAD_DEP_TOOLING_EXACT:
            continue
        if any(nl.startswith(p) for p in _DEAD_DEP_TOOLING_PREFIXES):
            continue
        out.append(name)
    return out


async def _find_existing_files(
    vcs: Any,
    repo_url: str,
    filenames: list[str],
) -> set[str]:
    """Return the repo-relative paths of every file under the repo whose
    basename matches one of `filenames`.

    Uses one `find` invocation inside the sandbox when a clone succeeded
    (single fast container exec, no per-candidate API hits).  Falls back
    to the GitHub Contents API for repos too large to clone — that path
    is slower but never wedges the pipeline.  Empty input returns an
    empty set without any I/O.
    """
    if not filenames:
        return set()

    # ── Sandbox path: one `find` covers all candidates ──────────────
    if getattr(vcs, "clone_succeeded", False):
        try:
            name_clauses: list[str] = []
            for fn in filenames:
                if name_clauses:
                    name_clauses.append("-o")
                name_clauses.extend(["-name", fn])
            cmd = ["find", "/repo", "-type", "f", "("] + name_clauses + [")"]
            loop = asyncio.get_event_loop()
            res = await loop.run_in_executor(
                None, lambda: vcs.exec(cmd, timeout=30),
            )
            if getattr(res, "exit_code", 1) == 0:
                paths: set[str] = set()
                for line in (res.stdout or "").splitlines():
                    s = line.strip()
                    if not s:
                        continue
                    # find prints `/repo/<relpath>`; strip the prefix.
                    if s.startswith("/repo/"):
                        s = s[len("/repo/"):]
                    elif s.startswith("/repo"):
                        s = s[len("/repo"):]
                    if s:
                        paths.add(s.lstrip("/"))
                return paths
            logger.warning(
                "[code_intelligence] sandbox find exited %s: %s",
                getattr(res, "exit_code", "?"),
                (getattr(res, "stderr", "") or "")[:200],
            )
        except Exception as exc:
            logger.warning(
                "[code_intelligence] sandbox find failed: %r — falling back to Contents API",
                exc,
            )

    # ── API fallback: walk the tree once per filename ───────────────
    found: set[str] = set()
    for fn in filenames:
        try:
            entries = await vcs.find_files(repo_url, fn)
            for e in entries:
                p = getattr(e, "path", "").lstrip("/")
                if p:
                    found.add(p)
        except Exception as exc:
            logger.debug(
                "[code_intelligence] find_files(%s) failed: %r", fn, exc,
            )
    return found

class CodeIntelligenceAgent(BaseAgent):
    name = "code_intelligence"
    description = "Analyzes the repository and infers architecture type, stack, and entry points."

    def __init__(self):
        super().__init__()

    async def _prefetch_deterministic_inputs(self, tools: list[Any]) -> dict[str, str]:
        """Run deterministic analysis tools once and pass results as trusted context."""
        tools_by_name = {getattr(t, "name", ""): t for t in tools}
        prefetched: dict[str, str] = {}

        for tool_name in DETERMINISTIC_PREFETCH_TOOLS:
            tool_obj = tools_by_name.get(tool_name)
            if not tool_obj:
                continue

            try:
                raw_result = await asyncio.wait_for(tool_obj.ainvoke({}), timeout=45)
                if isinstance(raw_result, (dict, list)):
                    text_result = json.dumps(raw_result, ensure_ascii=False)
                else:
                    text_result = str(raw_result)

                # Structural tools are ground truth — never truncate them.
                # get_dependencies returns a large JSON array used programmatically;
                # don't truncate it either (truncation breaks json.loads in _collect_tool_artifacts).
                # Advisory analysis tools get a 4 000-char cap to avoid bloating the prompt.
                _no_truncate = STRUCTURAL_PREFETCH_TOOLS | {"get_dependencies"}
                if tool_name not in _no_truncate and len(text_result) > 4000:
                    text_result = text_result[:4000] + "\n... [truncated]"
                prefetched[tool_name] = text_result
            except Exception as exc:
                prefetched[tool_name] = f"unavailable: {type(exc).__name__}"

        return prefetched

    async def _prefetch_service_files(
        self,
        vcs: "BaseVCSAdapter",
        repo_url: str,
        structural_skeleton: dict[str, str],
    ) -> dict[str, dict[str, str]]:
        """Pre-read Dockerfile + primary manifest for every service.

        When the ACI sandbox is available (clone_succeeded=True), uses two batch
        exec calls (base64-encoded Python3 scripts) to read all files in one
        round-trip — same approach as run_syft.  Falls back to the GitHub
        Contents API with a concurrency semaphore when no sandbox is present.

        Returns {service_name: {"dockerfile": content, "manifest_file": name, "manifest": content}}
        """
        dockerfile_map: dict[str, str] = {}
        service_paths: dict[str, str] = {}
        for raw in structural_skeleton.values():
            try:
                parsed = json.loads(raw) if isinstance(raw, str) else raw
                if not isinstance(parsed, dict):
                    continue
                dockerfile_map.update(parsed.get("dockerfile_map") or {})
                service_paths.update(parsed.get("service_paths") or {})
                # discover_services candidates: each {name, path, has_dockerfile, ...}
                # Compose-derived service_paths win on name collision (already populated).
                for cand in (parsed.get("discovered_services") or []):
                    if not isinstance(cand, dict):
                        continue
                    cname = str(cand.get("name") or "").strip()
                    cpath = str(cand.get("path") or "").strip()
                    if cname and cname not in service_paths:
                        service_paths[cname] = cpath or cname
            except Exception:
                continue

        all_services = sorted(set(list(dockerfile_map) + list(service_paths)))
        if not all_services:
            return {}

        MANIFEST_CANDIDATES = [
            "requirements.txt", "pyproject.toml",
            "package.json",
            "go.mod",
            "CMakeLists.txt",
            "Cargo.toml",
            "pom.xml", "build.gradle", "build.gradle.kts",
            "Gemfile",
            "composer.json",
            "mix.exs",
        ]

        # Build the effective dockerfile path for each service (fall back to
        # <service_path>/Dockerfile when dockerfile_map has no entry).
        df_paths: dict[str, str] = {}
        for name in all_services:
            df_paths[name] = dockerfile_map.get(name) or f"{service_paths.get(name, name)}/Dockerfile"

        out: dict[str, dict[str, str]] = {}

        # ── Fast path: batch exec inside the cloned sandbox ───────────────────
        if getattr(vcs, "clone_succeeded", False):
            loop = asyncio.get_running_loop()

            # --- Single in-sandbox parse pass (baked-in script) -----------------
            # Invokes /opt/helex/scripts/svc_parse.py directly.  The old
            # approach base64-wrote an inline script via `python3 -c
            # "open(...).write(b64decode(b'...'))"` — ACI's argv→sh -c
            # mangled the `+` chars in standard base64, corrupting the
            # script so it never produced the `||` sentinel and the
            # pipeline silently fell back to the GitHub API on EVERY run.
            # Now: pass {services, df_paths} as a URL-safe-b64 argv token
            # and read a gzip+b64 framed result (same transport as
            # scip_index / edge_finder).
            _svc_for_parse = {n: service_paths.get(n, n) for n in all_services}
            _spec = {"services": _svc_for_parse, "df_paths": df_paths}
            _spec_b64 = base64.urlsafe_b64encode(
                json.dumps(_spec).encode()
            ).decode()
            parse_result = await loop.run_in_executor(
                None,
                lambda: vcs.exec(
                    ["python3", "/opt/helex/scripts/svc_parse.py", _spec_b64],
                    timeout=90,
                ),
            )
            _raw_stdout = parse_result.stdout or ""
            logger.info(
                "[code_intelligence] parse exec: exit=%s stdout_len=%d has_sentinel=%s",
                parse_result.exit_code, len(_raw_stdout),
                ("||GZ:" in _raw_stdout or "||" in _raw_stdout),
            )
            try:
                _ansi = re.compile(r'\x1b(?:\[[0-9;?]*[A-Za-z]|[^\[])')
                _cleaned = _ansi.sub("", _raw_stdout)
                # A crashed svc_parse emits a PARTIAL main frame then the
                # crash-recovery frame; a single non-greedy
                # `||GZ:(.*?)||` grabs the truncated first one (its
                # "terminator" is the next frame's `||GZ:` prefix) →
                # "invalid distance too far back" on gunzip, and the real
                # traceback in the recovery frame is never seen.  Decode
                # EVERY `||GZ:` / `||` frame, keep the last valid JSON.
                import gzip as _gz
                _starts = [
                    mm.start()
                    for mm in re.finditer(r"\|\|(?:GZ:)?", _cleaned)
                ]
                _parsed = None
                for _i, _s in enumerate(_starts):
                    _seg = _cleaned[_s:(_starts[_i + 1]
                                        if _i + 1 < len(_starts)
                                        else len(_cleaned))]
                    _gzf = _seg.startswith("||GZ:")
                    _body = _seg[5:] if _gzf else _seg[2:]
                    _body = re.sub(r"[^A-Za-z0-9+/]", "", _body)
                    if not _body:
                        continue
                    _body += "=" * ((4 - len(_body) % 4) % 4)
                    try:
                        _d = base64.b64decode(_body)
                        if _gzf:
                            _d = _gz.decompress(_d)
                        _c = json.loads(_d.decode("utf-8", errors="replace"))
                        if isinstance(_c, dict):
                            _parsed = _c  # last valid wins
                    except Exception:
                        continue
                if isinstance(_parsed, dict) and _parsed.get("fatal_error"):
                    logger.warning(
                        "[code_intelligence] svc_parse crashed:\n%s",
                        str(_parsed["fatal_error"])[:1500],
                    )
                elif isinstance(_parsed, dict):
                    out["_sandbox_parsed"] = _parsed
                    logger.info(
                        "[code_intelligence] sandbox parse: %d services with metadata",
                        len(_parsed),
                    )
                elif _starts:
                    logger.warning(
                        "[code_intelligence] sandbox parse: no decodable "
                        "frame (stdout_len=%d)", len(_raw_stdout),
                    )
            except Exception as exc:
                logger.warning("[code_intelligence] sandbox parse failed: %s", exc)

        # ── Fallback: GitHub Contents API ─────────────────────────────────────
        # Runs when: (a) no sandbox, OR (b) sandbox exec failed / produced no
        # output.  This ensures services are never left empty due to ACI exec
        # connectivity issues.
        if "_sandbox_parsed" not in out:
            logger.info(
                "[code_intelligence] sandbox parse unavailable, falling back to GitHub API"
            )
            sem = asyncio.Semaphore(5)

            async def _read_one(name: str) -> tuple[str, dict[str, str]]:
                files: dict[str, str] = {}
                async with sem:
                    df_path = df_paths[name]
                    try:
                        content = await asyncio.wait_for(
                            vcs.read_file(repo_url, df_path), timeout=15
                        )
                        if content:
                            files["dockerfile"] = content[:6000]
                    except Exception:
                        pass

                    svc_path = service_paths.get(name, name)
                    for manifest in MANIFEST_CANDIDATES:
                        try:
                            content = await asyncio.wait_for(
                                vcs.read_file(repo_url, f"{svc_path}/{manifest}"), timeout=15
                            )
                            if content:
                                files["manifest_file"] = manifest
                                files["manifest"] = content[:6000]
                                break
                        except Exception:
                            continue
                return name, files

            results = await asyncio.gather(
                *[_read_one(n) for n in all_services], return_exceptions=True
            )
            for item in results:
                if isinstance(item, tuple):
                    name, files = item
                    if files:
                        out[name] = files

        logger.info(
            "[code_intelligence] pre-read service files: %d/%d services have data",
            len(out), len(all_services),
        )
        return out

    @staticmethod
    def _parse_service_files(
        service_files: dict[str, dict[str, str]],
        service_paths: dict[str, str],
    ) -> dict[str, dict]:
        """Deterministically extract per-service metadata from pre-read Dockerfiles/manifests.

        Returns {service_name: {language, framework, entry_point, start_command,
                                build_command, build_output_dir, exposed_ports, runtime_version}}
        """
        _FROM_LANGUAGE: dict[str, str] = {
            "golang":                      "Go",
            "python":                      "Python",
            "node":                        "JavaScript",
            "oven/bun":                    "JavaScript",   # Bun — JS/TS, upgraded later by tsconfig check
            "denoland/deno":               "TypeScript",
            "eclipse-temurin":             "Java",
            "openjdk":                     "Java",
            "amazoncorretto":              "Java",
            "gcr.io/distroless/java":      "Java",
            "bellsoft/liberica":           "Java",
            "azul/zulu":                   "Java",
            "gradle":                      "Java",         # Gradle builds Java AND Kotlin; manifest pins Kotlin
            "maven":                       "Java",
            "mcr.microsoft.com/dotnet":    "C#",
            "dotnet/aspnet":               "C#",
            "dotnet/runtime":              "C#",
            "dotnet/sdk":                  "C#",
            "rust":                        "Rust",
            "php":                         "PHP",
            "ruby":                        "Ruby",
            "elixir":                      "Elixir",
            "hexpm/elixir":                "Elixir",
            "erlang":                      "Erlang",
            "kotlin":                      "Kotlin",
            "swift":                       "Swift",
            "gcc":                         "C++",
            "clang":                       "C++",
            "scala":                       "Scala",
            "pytorch/pytorch":             "Python",
            "tensorflow/tensorflow":       "Python",
            "jupyter/":                    "Python",
        }
        # Images whose containers ARE the service — no user source code compiled on top.
        # When FROM matches one of these prefixes, language stays "" (infra node).
        _INFRA_PREFIXES = (
            # Proxies / API gateways
            "nginx:", "nginx@", "envoyproxy/", "traefik:", "traefik@",
            "haproxy:", "haproxy@",
            # Observability
            "jaegertracing/", "prom/", "grafana/", "openzipkin/",
            "otel/", "ghcr.io/open-telemetry/",
            # Feature flags / experimentation
            "ghcr.io/open-feature/",
            # Relational databases
            "postgres:", "postgres@", "mysql:", "mysql@", "mariadb:",
            "bitnami/postgresql", "bitnami/mysql", "bitnami/mariadb",
            # NoSQL databases
            "mongo:", "mongo@", "cassandra:", "couchdb:", "neo4j:",
            "bitnami/mongodb", "bitnami/cassandra",
            "cockroachdb/", "ghcr.io/cockroachdb/",
            # Caches
            "redis:", "redis@", "memcached:", "valkey/", "bitnami/redis",
            # Search
            "opensearchproject/", "elasticsearch:", "docker.elastic.co/",
            "kibana:", "logstash:", "bitnami/elasticsearch",
            # Message queues / brokers
            "bitnami/kafka", "confluentinc/", "apache/kafka",
            "rabbitmq:", "rabbitmq@", "nats:", "nats@",
            "bitnami/rabbitmq", "bitnami/nats",
            # Object storage
            "minio/", "bitnami/minio",
            # Secrets / service discovery
            "vault:", "hashicorp/vault", "consul:", "hashicorp/consul",
            # Time-series / metrics stores
            "influxdb:", "telegraf:", "victoriametrics/",
            # Generic bitnami infra catchall (bitnami only packages infra)
            "bitnami/zookeeper", "bitnami/etcd",
        )

        _MANIFEST_FRAMEWORKS: dict[str, dict[str, str]] = {
            "requirements.txt": {
                "fastapi":   "FastAPI",   "flask":     "Flask",
                "django":    "Django",    "tornado":   "Tornado",
                "starlette": "Starlette", "aiohttp":   "aiohttp",
                "sanic":     "Sanic",     "falcon":    "Falcon",
                "pyramid":   "Pyramid",   "bottle":    "Bottle",
                "locust":    "Locust",    "mkdocs":    "MkDocs",
                "grpc":      "gRPC",      "celery":    "Celery",
            },
            "pyproject.toml": {
                "fastapi":   "FastAPI",   "flask":     "Flask",
                "django":    "Django",    "aiohttp":   "aiohttp",
                "sanic":     "Sanic",     "starlette": "Starlette",
                "locust":    "Locust",    "celery":    "Celery",
            },
            "package.json": {
                "@nestjs/core":    "NestJS",   "express":       "Express",
                "\"next\"":        "Next.js",  "fastify":       "Fastify",
                "koa":             "Koa",      "@hapi/hapi":    "Hapi",
                "hono":            "Hono",     "moleculer":     "Moleculer",
                "\"react\"":       "React",    "\"vue\"":       "Vue",
                "@angular/core":   "Angular",  "svelte":        "Svelte",
                "nuxt":            "Nuxt",     "\"remix\"":     "Remix",
                "@trpc/server":    "tRPC",     "graphql":       "GraphQL",
            },
            "go.mod": {
                "gin-gonic/gin":    "Gin",    "labstack/echo":   "Echo",
                "gofiber/fiber":    "Fiber",  "go-chi/chi":      "Chi",
                "gorilla/mux":      "Gorilla","beego/beego":      "Beego",
                "google.golang.org/grpc": "gRPC",
            },
            "Cargo.toml": {
                "actix-web": "Actix-Web", "rocket":  "Rocket",
                "axum":      "Axum",      "warp":    "Warp",
                "tonic":     "Tonic",     "poem":    "Poem",
                "salvo":     "Salvo",     "ntex":    "ntex",
            },
            "pom.xml": {
                "spring-boot": "Spring Boot", "quarkus":   "Quarkus",
                "micronaut":   "Micronaut",   "vertx":     "Vert.x",
                "jakarta":     "Jakarta EE",
            },
            "build.gradle": {
                "org.springframework.boot": "Spring Boot",
                "spring-boot":              "Spring Boot",
                "quarkus":                  "Quarkus",
                "micronaut":                "Micronaut",
            },
            "build.gradle.kts": {
                "org.springframework.boot": "Spring Boot",
                "spring-boot":              "Spring Boot",
                "quarkus":                  "Quarkus",
                "micronaut":                "Micronaut",
            },
            "Gemfile": {
                "rails":   "Rails",   "sinatra": "Sinatra",
                "hanami":  "Hanami",  "grape":   "Grape",
                "roda":    "Roda",
            },
            "composer.json": {
                "laravel/framework":   "Laravel",  "symfony/":       "Symfony",
                "slim/slim":           "Slim",     "cakephp/cakephp":"CakePHP",
                "yiisoft/yii2":        "Yii",      "codeigniter4/":  "CodeIgniter",
            },
            "mix.exs": {
                "phoenix":  "Phoenix", "plug":      "Plug",
                "broadway": "Broadway","absinthe":  "Absinthe",
            },
            "CMakeLists.txt": {
                "grpc": "gRPC", "protobuf": "Protocol Buffers",
            },
        }

        _BUILD_OUTPUT: dict[str, str] = {
            "Go":         "/app",
            "JavaScript": "dist/",
            "TypeScript": "dist/",
            "C#":         "/app/build",
            "Java":       "/app/build",
            "Kotlin":     "/app/build",
            "Rust":       "target/release",
            "C++":        "/app/build",
            "Ruby":       "",
            "PHP":        "",
            "Elixir":     "_build/prod/rel",
        }

        result: dict[str, dict] = {}

        for name, files in service_files.items():
            dockerfile       = files.get("dockerfile", "")
            manifest         = files.get("manifest", "")
            mf_file          = files.get("manifest_file", "")
            # Pre-extracted by the EXPOSE batch — full-file grep, no char limit.
            # Takes precedence over Dockerfile text parse (which may be truncated).
            pre_expose_ports: list[int] = files.get("expose_ports", [])
            healthcheck_line: str       = files.get("healthcheck_line", "")

            language        = ""
            framework       = ""
            entry_point     = ""
            start_command   = ""
            build_command   = ""
            exposed_ports: list[int] = list(pre_expose_ports)  # start from grep results
            runtime_version = ""
            runtime_arg_versions: dict[str, str] = {}

            # ── Parse Dockerfile ─────────────────────────────────────────────
            for raw_line in dockerfile.splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                upper = line.upper()

                if upper.startswith("ARG "):
                    arg_body = line[4:].strip()
                    if "=" in arg_body:
                        arg_name, arg_value = arg_body.split("=", 1)
                        arg_name = arg_name.strip()
                        arg_value = arg_value.strip().strip('"').strip("'")
                        if arg_name.endswith("_VERSION") and arg_value and arg_value[0].isdigit():
                            runtime_arg_versions[arg_name] = arg_value

                elif upper.startswith("FROM ") and not language:
                    # BuildKit multi-platform Dockerfiles prefix the image with
                    # --platform=... flags.  Skip all flag tokens to get the image.
                    rest = line[5:].split()
                    image_ref = next((t for t in rest if not t.startswith("--")), "")
                    if not image_ref:
                        continue
                    image_lc = image_ref.lower()
                    # Strip registry prefixes so "docker.io/library/python:3.14"
                    # matches the "python" prefix just like "python:3.14" does.
                    for _reg in ("docker.io/library/", "docker.io/", "registry-1.docker.io/library/"):
                        if image_lc.startswith(_reg):
                            image_lc = image_lc[len(_reg):]
                            break
                    # Infra image — no source language; continue to parse
                    # EXPOSE/CMD/ENTRYPOINT from subsequent lines (needed for
                    # nginx-based custom services like image-provider).
                    if any(image_lc.startswith(p.lower()) for p in _INFRA_PREFIXES):
                        continue
                    for prefix, lang in _FROM_LANGUAGE.items():
                        if image_lc.startswith(prefix.lower()):
                            language = lang
                            # Extract version from tag, ignore non-numeric suffixes
                            if ":" in image_lc:
                                tag = image_lc.split(":")[1].split("-")[0]
                                if tag.startswith("${") and tag.endswith("}"):
                                    arg_name = tag[2:-1]
                                    if runtime_arg_versions.get(arg_name):
                                        runtime_version = runtime_arg_versions[arg_name]
                                elif tag and tag[0].isdigit():
                                    runtime_version = tag
                            break

                elif upper.startswith("EXPOSE ") and not pre_expose_ports:
                    # Only parse from truncated Dockerfile text when the full-file
                    # grep batch didn't already supply authoritative port data.
                    for tok in line[7:].split():
                        port_str = tok.split("/")[0]
                        if port_str.isdigit():
                            port_int = int(port_str)
                            if port_int not in exposed_ports:
                                exposed_ports.append(port_int)

                elif upper.startswith("RUN ") and not build_command:
                    cmd = line[4:].strip()
                    # Skip OS-level package manager commands — not the app build
                    _os_install = cmd.startswith((
                        "apt-get", "apt ", "apk ", "yum ", "dnf ",
                        "zypper ", "pacman ", "brew ", "choco ",
                    ))
                    _app_build = any(kw in cmd for kw in [
                        "npm run", "npm install", "npm ci",
                        "yarn install", "yarn build", "yarn ci",
                        "pnpm install", "pnpm build",
                        "pip install -r", "pip install --",
                        "poetry install", "pipenv install",
                        "go build", "go install",
                        "cargo build", "cargo install",
                        "mvn", "gradlew", "gradle ",
                        "dotnet build", "dotnet publish", "dotnet restore",
                        "mix deps", "mix compile", "mix release",
                        "bundle install", "bundle exec",
                        "composer install", "composer update",
                        "cmake", "make ", "gcc ", "g++ ", "clang ",
                    ])
                    if not _os_install and _app_build:
                        build_command = cmd[:250]

                elif upper.startswith("ENTRYPOINT "):
                    raw = line[11:].strip()
                    try:
                        parts = json.loads(raw)
                        entry_point   = " ".join(str(p) for p in parts)
                        start_command = entry_point
                    except Exception:
                        entry_point   = raw
                        start_command = raw

                elif upper.startswith("CMD ") and not start_command:
                    raw = line[4:].strip()
                    try:
                        parts = json.loads(raw)
                        start_command = " ".join(str(p) for p in parts)
                        if not entry_point:
                            entry_point = start_command
                    except Exception:
                        start_command = raw
                        if not entry_point:
                            entry_point = raw

            # ── Detect framework from manifest ────────────────────────────────
            if manifest and mf_file:
                fw_map = _MANIFEST_FRAMEWORKS.get(mf_file, {})
                for keyword, fw_name in fw_map.items():
                    if keyword.lower() in manifest.lower():
                        framework = fw_name
                        break
                # manifest file type pins language — also corrects FROM-line heuristics.
                # build.gradle.kts is definitive proof of Kotlin even if FROM was gradle:*
                # (which we map to Java by default since Gradle serves both JVM languages).
                _MF_LANG: dict[str, str] = {
                    "mix.exs":          "Elixir",
                    "Gemfile":          "Ruby",
                    "Cargo.toml":       "Rust",
                    "go.mod":           "Go",
                    "CMakeLists.txt":    "C++",
                    "composer.json":    "PHP",
                    "build.gradle":     "Java",
                    "build.gradle.kts": "Kotlin",
                }
                if mf_file in _MF_LANG:
                    _mf_lang = _MF_LANG[mf_file]
                    if not language:
                        language = _mf_lang
                    elif mf_file == "build.gradle.kts" and language == "Java":
                        # gradle:* FROM mapped to Java; .kts manifest overrides to Kotlin
                        language = "Kotlin"
                # .csproj files → C#
                if not language and mf_file.endswith(".csproj"):
                    language = "C#"

            if language and not runtime_version:
                _runtime_arg_name = {
                    "Elixir": "ELIXIR_VERSION",
                    "Erlang": "ERLANG_VERSION",
                    "Python": "PYTHON_VERSION",
                    "Go": "GO_VERSION",
                    "Java": "JAVA_VERSION",
                    "Kotlin": "KOTLIN_VERSION",
                    "Ruby": "RUBY_VERSION",
                    "PHP": "PHP_VERSION",
                    "Rust": "RUST_VERSION",
                    "C#": "DOTNET_VERSION",
                    "JavaScript": "NODE_VERSION",
                    "TypeScript": "NODE_VERSION",
                }.get(language)
                if _runtime_arg_name and runtime_arg_versions.get(_runtime_arg_name):
                    runtime_version = runtime_arg_versions[_runtime_arg_name]

            # ── Manifest file wins over ARG-variable heuristics ──────────────
            # package.json is definitive proof of a JS/TS project.  When a
            # multi-stage Dockerfile has e.g. `mix deps.get` in an early stage
            # but ships a Node.js final image, the heuristic picks Elixir; the
            # manifest overrides that.
            if mf_file == "package.json" and language not in ("JavaScript", "TypeScript"):
                language = "JavaScript"

            # ── JavaScript → TypeScript upgrade ───────────────────────────────
            # Node.js images are used for both JS and TS projects.  Detect TS by
            # looking for tsconfig.json in the Dockerfile COPY lines, or
            # "typescript" in package.json contents.
            if language == "JavaScript":
                df_lower = dockerfile.lower()
                mf_lower = manifest.lower() if manifest else ""
                if "tsconfig.json" in df_lower or "typescript" in mf_lower or ".ts " in df_lower:
                    language = "TypeScript"

            # ── ARG-variable FROM fallback ────────────────────────────────────
            # Some Dockerfiles use `FROM ${BUILDER_IMAGE}` where the image name
            # is defined via an ARG — we can't resolve it, so language stays "".
            # Recover the language from build artifacts in the Dockerfile.
            if not language and (build_command or entry_point):
                _bc = build_command.lower()
                _ep = entry_point.lower()
                if "gradle" in _bc or ".jar" in _ep:
                    language = "Kotlin" if "gradle" in _bc else "Java"
                elif "mvn " in _bc or "mvnw" in _bc:
                    language = "Java"
                elif "go build" in _bc or "go run" in _bc:
                    language = "Go"
                elif "npm " in _bc or "yarn " in _bc or "node " in _ep:
                    language = "JavaScript"
                elif "pip install" in _bc or "python" in _ep:
                    language = "Python"
                elif "cargo build" in _bc:
                    language = "Rust"
                elif "cmake" in _bc or "make " in _bc or "g++" in _bc or "clang++" in _bc:
                    language = "C++"
                elif "mix " in _bc or "elixir" in _ep:
                    language = "Elixir"
                elif "dotnet build" in _bc or ".dll" in _ep:
                    language = "C#"

            build_output_dir = _BUILD_OUTPUT.get(language, "")
            path = service_paths.get(name, name)

            # ── Extract dependencies from manifest ────────────────────────────
            deps: dict[str, str] = {}
            if manifest and mf_file:
                try:
                    if mf_file == "requirements.txt":
                        for _ln in manifest.splitlines():
                            _ln = _ln.strip()
                            if not _ln or _ln.startswith('#') or _ln.startswith('-'):
                                continue
                            if '==' in _ln:
                                _n, _v = _ln.split('==', 1)
                                deps[_n.strip()] = _v.strip().split()[0]
                            else:
                                _pkg = re.split(r'[>=<!;\[ ]', _ln)[0].strip()
                                if _pkg and re.match(r'^[A-Za-z0-9._-]+$', _pkg):
                                    deps[_pkg] = ""
                    elif mf_file == "package.json":
                        _pkg_data = json.loads(manifest)
                        # Build tools commonly live in devDependencies
                        # (`vite`, `@vitejs/plugin-react`, `@sveltejs/kit`,
                        # `react-scripts`, `gatsby-cli`, …) — the frontend
                        # shape resolver keys off these to decide STATIC_SITE
                        # vs SSR_APP, so we union both sections into deps.
                        # Runtime-only consumers can still distinguish by
                        # consulting the original package.json if needed.
                        for _section in ("dependencies", "devDependencies",
                                         "peerDependencies"):
                            for _k, _v in (_pkg_data.get(_section) or {}).items():
                                deps[str(_k)] = str(_v)
                    elif mf_file == "go.mod":
                        _in_require = False
                        for _ln in manifest.splitlines():
                            _ln = _ln.strip()
                            if _ln == "require (":
                                _in_require = True; continue
                            if _ln == ")" and _in_require:
                                _in_require = False; continue
                            if _ln.startswith("require ") or _in_require:
                                _parts = _ln.replace("require ", "").split()
                                if len(_parts) >= 2 and '/' in _parts[0] and not _parts[0].startswith('//'):
                                    deps[_parts[0]] = _parts[1]
                    elif mf_file == "Cargo.toml":
                        _in_deps = False
                        for _ln in manifest.splitlines():
                            _ln = _ln.strip()
                            if _ln.startswith('[') and 'dependencies' in _ln.lower():
                                _in_deps = True; continue
                            if _ln.startswith('[') and _in_deps:
                                _in_deps = False; continue
                            if _in_deps and '=' in _ln and not _ln.startswith('#'):
                                _n, _v_raw = _ln.split('=', 1)
                                _n = _n.strip()
                                _v_raw = _v_raw.strip()
                                # Handle dict syntax: { version = "1.0", features = [...] }
                                if _v_raw.startswith('{'):
                                    _vm = re.search(r'version\s*=\s*"([^"]+)"', _v_raw)
                                    _v = _vm.group(1) if _vm else ""
                                else:
                                    _v = _v_raw.strip('"').strip("'").split(' ')[0]
                                if re.match(r'^[A-Za-z0-9_-]+$', _n):
                                    deps[_n] = _v
                    elif mf_file == "pom.xml":
                        # Extract deps from within <dependency> blocks only —
                        # pairing by index is wrong because <version> also appears
                        # in <parent>, <project>, <plugin> elements.
                        for _dep_block in re.finditer(
                            r'<dependency>(.*?)</dependency>', manifest, re.DOTALL
                        ):
                            _blk = _dep_block.group(1)
                            _art_m = re.search(r'<artifactId>([^<]+)</artifactId>', _blk)
                            _ver_m = re.search(r'<version>([^<]+)</version>', _blk)
                            if _art_m:
                                deps[_art_m.group(1).strip()] = (
                                    _ver_m.group(1).strip() if _ver_m else ""
                                )
                    elif mf_file in ("build.gradle", "build.gradle.kts"):
                        # Groovy/Kotlin DSL: implementation("group:artifact:version") or
                        # implementation 'group:artifact:version'
                        for _m in re.finditer(
                            r"""(?:implementation|api|compileOnly|runtimeOnly|testImplementation)\s*[\('"]([\w.\-]+:[\w.\-]+)(?::([\w.\-]+))?['"]\)?""",
                            manifest,
                        ):
                            _coord = _m.group(1)
                            _ver   = _m.group(2) or ""
                            _art   = _coord.split(":")[-1]
                            if _art and re.match(r'^[\w.\-]+$', _art):
                                deps[_art] = _ver
                    elif mf_file == "Gemfile":
                        for _ln in manifest.splitlines():
                            _ln = _ln.strip()
                            if not _ln or _ln.startswith('#'): continue
                            _gm = re.match(r"""gem\s+['"]([A-Za-z0-9._-]+)['"](?:\s*,\s*['"]([^'"]+)['"])?""", _ln)
                            if _gm:
                                deps[_gm.group(1)] = _gm.group(2) or ""
                    elif mf_file == "composer.json":
                        _pkg_data = json.loads(manifest)
                        for _k, _v in _pkg_data.get("require", {}).items():
                            deps[str(_k)] = str(_v)
                    elif mf_file == "CMakeLists.txt":
                        for _m in re.finditer(r'find_package\s*\(\s*([A-Za-z0-9_.+-]+)', manifest):
                            deps[_m.group(1)] = ""
                    elif mf_file.endswith(".csproj"):
                        for _m in re.finditer(r'<PackageReference\s+Include="([^"]+)"(?:[^/]|\n)*?(?:Version="([^"]+)")?', manifest):
                            _pkg = _m.group(1)
                            _ver = _m.group(2) or ""
                            if _pkg:
                                deps[_pkg] = _ver
                except Exception:
                    pass

            if language or exposed_ports or entry_point:
                result[name] = {
                    "language":         language,
                    "framework":        framework,
                    "path":             path,
                    "entry_point":      entry_point,
                    "start_command":    start_command,
                    "build_command":    build_command,
                    "build_output_dir": build_output_dir,
                    "exposed_ports":    exposed_ports,
                    "runtime_version":  runtime_version,
                    "dependencies":     deps,
                    "healthcheck_line": healthcheck_line,
                    # Raw Dockerfile text — required by Step 9e's
                    # dockerfile_parser (base_image / stages / workdir /
                    # healthcheck).  Without this the fallback path left
                    # dockerfile_facts=None even though the GitHub API
                    # successfully fetched the Dockerfile.
                    "dockerfile":       dockerfile,
                }

        return result

    async def _prefetch_cicd_files(
        self,
        vcs: "BaseVCSAdapter",
        repo_url: str,
    ) -> dict[str, Any]:
        """Pre-read CI/CD workflow files and extract deployment metadata.

        Returns a dict with keys:
          platform          — "github_actions" | "circleci" | "jenkins" | "gitlab_ci" | ""
          config_path       — path to the primary CI/CD config file
          deployment_target — "kubernetes" | "container" | "serverless" | "paas" | ""
          image_names       — list[str]: docker image names referenced in workflows
          deploy_commands   — list[str]: deployment CLI commands found
        """
        _CICD_CANDIDATES = [
            (".circleci/config.yml", "circleci"),
            ("Jenkinsfile",          "jenkins"),
            (".gitlab-ci.yml",       "gitlab_ci"),
            (".travis.yml",          "travis"),
            ("azure-pipelines.yml",  "azure_devops"),
            (".buildkite/pipeline.yml", "buildkite"),
            ("bitbucket-pipelines.yml", "bitbucket"),
        ]

        _TARGET_RULES: list[tuple[str, str]] = [
            ("kubectl",            "kubernetes"),
            ("helm upgrade",       "kubernetes"),
            ("helm install",       "kubernetes"),
            ("kustomize",          "kubernetes"),
            ("argocd",             "kubernetes"),
            ("flux",               "kubernetes"),
            ("gcloud run deploy",  "gcp_cloud_run"),
            ("aws ecs",            "aws_ecs"),
            ("aws lambda",         "serverless"),
            ("serverless deploy",  "serverless"),
            ("aws s3",             "aws_s3"),
            ("aws cloudfront",     "aws_s3"),
            ("az webapp",          "azure_app_service"),
            ("az container",       "azure_aci"),
            ("az aks",             "kubernetes"),
            ("fly deploy",         "paas"),
            ("railway",            "paas"),
            ("heroku",             "paas"),
            ("render",             "paas"),
            ("docker push",        "container"),
            ("docker build",       "container"),
        ]

        platform     = ""
        config_path  = ""
        deploy_target = ""
        image_names: list[str] = []
        deploy_cmds: list[str] = []

        def _parse_content(content: str, detected_platform: str, detected_path: str) -> None:
            nonlocal platform, config_path, deploy_target, image_names, deploy_cmds
            if detected_platform and not platform:
                platform    = detected_platform
                config_path = detected_path
            content_lc = content.lower()
            for kw, target in _TARGET_RULES:
                if kw in content_lc:
                    if not deploy_target or (target == "kubernetes" and deploy_target == "container"):
                        deploy_target = target
            # Extract docker image names: `docker build -t <image>` or `image: <image>`
            for _m in re.finditer(r'docker\s+build[^\n]*-t\s+([^\s]+)', content, re.IGNORECASE):
                _img = _m.group(1).split(":")[0].strip()
                if _img and _img not in image_names:
                    image_names.append(_img)
            for _m in re.finditer(r'(?:^|\s)image:\s*["\']?([a-z0-9/_.-]+(?::[a-z0-9._-]+)?)["\']?',
                                   content, re.IGNORECASE | re.MULTILINE):
                _img = _m.group(1).split(":")[0].strip()
                if _img and "/" in _img and _img not in image_names:
                    image_names.append(_img)
            # Deployment commands
            for _pat in (r'(kubectl\s+(?:apply|create|set image)[^\n]{0,120})',
                         r'(helm\s+(?:upgrade|install)[^\n]{0,120})',
                         r'(docker\s+push[^\n]{0,80})'):
                for _m in re.finditer(_pat, content, re.IGNORECASE):
                    _cmd = _m.group(1).strip()
                    if _cmd and _cmd not in deploy_cmds:
                        deploy_cmds.append(_cmd)

        # Pre-bind the GitHub Contents API fallback so we can call it
        # from either path (sandbox absent OR sandbox-detector returned
        # nothing).  Previously this was reachable only when the sandbox
        # was DOWN — meaning a silent in-sandbox exec failure (very real
        # given ACI's b64-stripping transport quirks) left ci_cd_platform
        # empty with no second chance.
        async def _api_fallback() -> None:
            sem = asyncio.Semaphore(3)

            async def _try_read(path: str, plat: str) -> None:
                async with sem:
                    try:
                        content = await asyncio.wait_for(
                            vcs.read_file(repo_url, path), timeout=10
                        )
                        if content:
                            _parse_content(content, plat, path)
                    except Exception:
                        pass

            tasks = []
            for _cand_path, _cand_plat in _CICD_CANDIDATES:
                tasks.append(_try_read(_cand_path, _cand_plat))
            try:
                wf_files = await asyncio.wait_for(
                    vcs.list_files(repo_url, ".github/workflows"), timeout=10
                )
                for _f in (wf_files or [])[:3]:
                    tasks.append(_try_read(_f.path, "github_actions"))
            except Exception:
                pass
            await asyncio.gather(*tasks, return_exceptions=True)

        sandbox_yielded_paths = False

        if getattr(vcs, "clone_succeeded", False):
            loop = asyncio.get_running_loop()

            # Transport-safe wrap: hex alphabet ([0-9a-f]) only — no `+`,
            # `/`, `_`, `-`, or `=` for ACI's URL-decoder to mangle.  The
            # previous std-b64 wrap was hitting the SAME failure the trivy
            # pipeline did: any `+` in the encoded script becomes a space
            # in transit, b64decode raises, Python exits 1, stdout empty,
            # and the outer `try/except: pass` swallows it without trace.
            def _bake_python(script_body: str) -> str:
                h = script_body.encode().hex()
                return f"exec(bytes.fromhex('{h}').decode())"

            # List .github/workflows/ to discover filenames, then batch-read them
            _list_script = "\n".join([
                "import json,glob,os",
                "paths=[]",
                "wf_dir='/repo/.github/workflows'",
                "if os.path.isdir(wf_dir):",
                "    paths=[f[len('/repo/'):] for f in glob.glob(wf_dir+'/*.yml')+glob.glob(wf_dir+'/*.yaml')]",
                # Also check other CI candidates
                "candidates=['.circleci/config.yml','Jenkinsfile','.gitlab-ci.yml','.travis.yml',",
                "            'azure-pipelines.yml','.buildkite/pipeline.yml','bitbucket-pipelines.yml']",
                "for c in candidates:",
                "    if os.path.exists('/repo/'+c): paths.append(c)",
                "print(json.dumps(paths))",
            ])
            _lres = await loop.run_in_executor(
                None, lambda: vcs.exec(
                    ["python3", "-c", _bake_python(_list_script)], timeout=20,
                )
            )
            _ansi_re = re.compile(r'\x1b(?:\[[0-9;?]*[A-Za-z]|[^\[])')
            def _clean(raw: str) -> str:
                return re.sub(r'[\x00-\x1f\x7f]', '', _ansi_re.sub("", raw)).strip()

            cicd_paths: list[str] = []
            try:
                _raw = _clean(_lres.stdout or "")
                _js  = _raw.find("[")
                if _js != -1:
                    cicd_paths = json.loads(_raw[_js:])
            except Exception as _exc:
                logger.warning(
                    "[code_intelligence] cicd path-list decode failed: %r "
                    "(stdout_len=%d)", _exc, len(_lres.stdout or ""),
                )

            if cicd_paths:
                sandbox_yielded_paths = True
                # Batch-read all discovered CI/CD files
                _read_script = "\n".join([
                    "import json",
                    f"paths={repr(cicd_paths)}",
                    "result={}",
                    "for p in paths:",
                    "    try:",
                    "        result[p]=open('/repo/'+p).read(4000)",
                    "    except: pass",
                    "print(json.dumps(result))",
                ])
                _rres = await loop.run_in_executor(
                    None, lambda: vcs.exec(
                        ["python3", "-c", _bake_python(_read_script)], timeout=30,
                    )
                )
                contents: dict[str, str] = {}
                try:
                    _raw2 = _clean(_rres.stdout or "")
                    _js2  = _raw2.find("{")
                    if _js2 != -1:
                        contents = json.loads(_raw2[_js2:])
                except Exception as exc:
                    logger.warning("[code_intelligence] cicd batch read failed: %s", exc)

                # Detect platform from paths and parse content
                for _path, _content in contents.items():
                    _plat = ""
                    if ".github/workflows" in _path:
                        _plat = "github_actions"
                    else:
                        for _cand_path, _cand_plat in _CICD_CANDIDATES:
                            if _path == _cand_path or _path.endswith(_cand_path):
                                _plat = _cand_plat
                                break
                    _parse_content(_content, _plat, _path)

        # Progressive fallback: if the sandbox path either wasn't available
        # OR returned nothing (silent transport failure), fall through to
        # the GitHub Contents API.  This used to be an `else` branch that
        # only fired when the sandbox was DOWN — repos like
        # jaffle_shop_duckdb where the sandbox came up but the detector
        # silently failed ended up with ci_cd_platform="" and no log.
        if not sandbox_yielded_paths:
            await _api_fallback()

        logger.info(
            "[code_intelligence] cicd_prefetch: platform=%r config=%r target=%r images=%d cmds=%d",
            platform, config_path, deploy_target, len(image_names), len(deploy_cmds),
        )
        return {
            "platform":          platform,
            "config_path":       config_path,
            "deployment_target": deploy_target,
            "image_names":       image_names,
            "deploy_commands":   deploy_cmds,
        }

    async def _execute(self, state: PipelineState) -> dict[str, Any]:
        repo_url = state.repo_url
        vcs = GitHubAdapter(settings.GITHUB_TOKEN)

        # Reuse the container `setup_sandbox` already cloned (stored in the
        # registry by run_id) instead of opening a SECOND sandbox here — that
        # redundant clone + container spin-up was the main reason this node was
        # slow, which delayed the downstream security gate. We point THIS fresh
        # adapter at the existing container (a separate object, so concurrent
        # execs stay thread-safe — this node runs in parallel with
        # source_security_scan); `cleanup_sandbox` still owns teardown, so we
        # use a no-op context here instead of `vcs.sandbox(...)`.
        from backend.shared.sandbox_registry import get_sandbox
        _shared = get_sandbox(state.run_id)
        if (_shared is not None
                and getattr(_shared, "clone_succeeded", False)
                and getattr(_shared, "container_name", None)):
            vcs.container_name  = _shared.container_name
            vcs.clone_succeeded = True
            sandbox_cm = contextlib.nullcontext()
            logger.info("[code_intelligence] reusing shared sandbox (container=%s) "
                        "— skipping redundant clone", vcs.container_name)
        else:
            # No shared sandbox (e.g. standalone invocation) — fall back to
            # opening (and tearing down) our own.
            sandbox_cm = vcs.sandbox(repo_url, settings.GITHUB_TOKEN)

        # ── Repo metadata ─────────────────────────────────────────────────────
        prefetched_meta: dict[str, Any] = {
            "name": "", "description": "", "default_branch": "",
            "languages": {}, "primary_language": "", "topics": [],
        }
        try:
            repo_meta = await vcs.get_repo_meta(repo_url)
            languages = repo_meta.languages or {}
            primary_language = ""
            if isinstance(languages, dict) and languages:
                try:
                    primary_language = max(languages, key=lambda k: languages[k])
                except Exception:
                    primary_language = next(iter(languages.keys()), "")
            prefetched_meta = {
                "name": repo_meta.name or "",
                "description": repo_meta.description or "",
                "default_branch": repo_meta.default_branch or "",
                "languages": languages,
                "primary_language": primary_language,
                "topics": repo_meta.topics or [],
            }
        except Exception as exc:
            logger.warning("[code_intelligence] repo metadata fetch failed: %r", exc)

        all_tools = build_tools(repo_url, vcs)

        async with sandbox_cm:
            prefetched_deterministic = await self._prefetch_deterministic_inputs(all_tools)

            structural_skeleton = {
                k: v for k, v in prefetched_deterministic.items()
                if k in STRUCTURAL_PREFETCH_TOOLS
            }
            tool_artifacts = self._extract_tool_json_artifacts(
                {"messages": []}, prefetched_deterministic
            )

            service_files = await self._prefetch_service_files(
                vcs, repo_url, structural_skeleton
            )

            svc_paths_for_parser: dict[str, str] = {}
            for raw_sk in structural_skeleton.values():
                try:
                    sk = json.loads(raw_sk) if isinstance(raw_sk, str) else raw_sk
                    if not isinstance(sk, dict):
                        continue
                    svc_paths_for_parser.update(sk.get("service_paths") or {})
                    # Also harvest discover_services candidates — required when
                    # there's no docker-compose (compose-less repos have no
                    # service_paths key but do have discovered_services).
                    for cand in (sk.get("discovered_services") or []):
                        if not isinstance(cand, dict):
                            continue
                        cn = str(cand.get("name") or "").strip()
                        cp = str(cand.get("path") or "").strip()
                        if cn and cn not in svc_paths_for_parser:
                            svc_paths_for_parser[cn] = cp or cn
                except Exception:
                    pass

            sandbox_parsed = service_files.pop("_sandbox_parsed", None)
            if sandbox_parsed is not None:
                parsed_service_data = sandbox_parsed
                logger.info(
                    "[code_intelligence] sandbox parse: %d services have metadata",
                    len(parsed_service_data),
                )
            else:
                parsed_service_data = self._parse_service_files(service_files, svc_paths_for_parser)
                logger.info(
                    "[code_intelligence] deterministic parse: %d/%d services have metadata",
                    len(parsed_service_data), len(service_files),
                )

            cicd_data = await self._prefetch_cicd_files(vcs, repo_url)
            iac_flags = await self._detect_iac_flags(vcs, repo_url)

            # ── AST extraction (tree-sitter) ─────────────────────────────────
            # Run after service discovery so we know which paths to walk.
            # Builds env_vars (required vs optional via default-arg detection),
            # ports, frameworks, entry points, cloud SDK refs per service.
            ast_facts: dict[str, Any] = {"tree_sitter_available": False, "services": {}}
            scip_facts: dict[str, Any] = {"scip_available": False, "services": {}}
            config_facts: dict[str, Any] = {"services": {}}
            edge_facts: dict[str, Any] = {"rules_ok": False, "services": {}}
            route_facts: dict[str, Any] = {"rules_ok": False, "services": {}}
            storage_facts: dict[str, Any] = {"rules_ok": False, "services": {}}
            if getattr(vcs, "clone_succeeded", False) and svc_paths_for_parser:
                try:
                    loop = asyncio.get_running_loop()
                    paths_to_scan = sorted(set(
                        p or "." for p in svc_paths_for_parser.values()
                    ))
                    ast_facts = await loop.run_in_executor(
                        None, vcs.run_ast_extract, paths_to_scan
                    )
                except Exception as exc:
                    logger.warning("[code_intelligence] AST extract failed: %r", exc)

                # SCIP indexing — runs after AST.  Indexers can take 30-120s per
                # service on a real repo; not blocking is fine because the rest
                # of the pipeline (kompose / manifest detection) doesn't depend
                # on SCIP facts.  But for V1 simplicity we run it inline.
                try:
                    scip_facts = await loop.run_in_executor(
                        None, vcs.run_scip_index, paths_to_scan
                    )
                except Exception as exc:
                    logger.warning("[code_intelligence] SCIP index failed: %r", exc)

                # Config-file collection (Phase 3) — Spring application.yml,
                # package.json scripts, pyproject.toml, .env files, Procfile.
                # Fast: single sandbox round-trip to read raw bytes; parsing
                # happens host-side with proper YAML/TOML libraries.
                try:
                    from backend.orchestrator.agents.code_intelligence.config_parser import (
                        parse_config_facts,
                    )
                    raw_config = await loop.run_in_executor(
                        None, vcs.run_config_collect, paths_to_scan
                    )
                    config_facts = parse_config_facts(raw_config)
                    _cfg_n_ports = sum(
                        len((s or {}).get("ports") or [])
                        for s in (config_facts.get("services") or {}).values()
                    )
                    _cfg_n_ext = sum(
                        len((s or {}).get("external_services") or [])
                        for s in (config_facts.get("services") or {}).values()
                    )
                    logger.info(
                        "[code_intelligence] config_facts: ports=%d external_services=%d",
                        _cfg_n_ports, _cfg_n_ext,
                    )
                except Exception as exc:
                    logger.warning("[code_intelligence] config parse failed: %r", exc)

                # Phase 4: cross-service edges via semgrep.  Runs after AST
                # and SCIP so we have framework + service-path context for
                # the host-side resolver.  Output stays raw (semgrep
                # findings); resolution to service names happens in Step 9f.
                try:
                    edge_facts = await loop.run_in_executor(
                        None, vcs.run_edge_extract, paths_to_scan
                    )
                    _n_findings = sum(
                        len((s or {}).get("findings") or [])
                        for s in (edge_facts.get("services") or {}).values()
                    )
                    logger.info(
                        "[code_intelligence] edge_facts: findings=%d",
                        _n_findings,
                    )
                except Exception as exc:
                    logger.warning("[code_intelligence] edge extract failed: %r", exc)
                    edge_facts = {"rules_ok": False, "services": {}}

                # Phase 6A: route definitions via semgrep.  Drives real
                # Ingress paths + readiness/liveness probe endpoints.
                try:
                    route_facts = await loop.run_in_executor(
                        None, vcs.run_route_extract, paths_to_scan
                    )
                    _n_routes = sum(
                        len((s or {}).get("findings") or [])
                        for s in (route_facts.get("services") or {}).values()
                    )
                    logger.info(
                        "[code_intelligence] route_facts: findings=%d",
                        _n_routes,
                    )
                except Exception as exc:
                    logger.warning("[code_intelligence] route extract failed: %r", exc)
                    route_facts = {"rules_ok": False, "services": {}}

                # Phase 6C Tier 2: storage definitions via semgrep —
                # embedded sqlite/duckdb, lmdb/chroma/level, upload dirs
                # that .env can't reveal.  Fused host-side with the
                # config-mined Tier-1 signals.
                try:
                    storage_facts = await loop.run_in_executor(
                        None, vcs.run_storage_extract, paths_to_scan
                    )
                    _n_stor = sum(
                        len((s or {}).get("findings") or [])
                        for s in (storage_facts.get("services") or {}).values()
                    )
                    logger.info(
                        "[code_intelligence] storage_facts: findings=%d",
                        _n_stor,
                    )
                except Exception as exc:
                    logger.warning("[code_intelligence] storage extract failed: %r", exc)
                    storage_facts = {"rules_ok": False, "services": {}}

                # ── Phase 2A–2J: ALL detection passes run in parallel ──────
                # Every resolver in Phase 2 is independent: 9 megapattern
                # greps in the sandbox + 2 per-service file-prefetch batches.
                # Running them via `asyncio.gather` collapses ~10x sequential
                # 30-s-bounded calls into one wave.  Each task carries its
                # own try/except so a single resolver's failure leaves the
                # other results intact; missing data degrades a section,
                # never the whole pipeline.
                from backend.orchestrator.agents.code_intelligence.cloud_sdk_resolver import (
                    build_grep_megapattern as _cloud_sdk_mp,
                )
                from backend.orchestrator.agents.code_intelligence.workload_kind_resolver import (
                    build_grep_megapattern as _wk_mp,
                    CONFIG_FILES_BY_SERVICE as _WK_CONFIG_FILES,
                )
                from backend.orchestrator.agents.code_intelligence.runtime_signals_resolver import (
                    build_grep_megapattern as _rs_mp,
                )
                from backend.orchestrator.agents.code_intelligence.observability_resolver import (
                    build_grep_megapattern as _obs_mp,
                )
                from backend.orchestrator.agents.code_intelligence.integrations_resolver import (
                    build_grep_megapattern as _int_mp,
                )
                from backend.orchestrator.agents.code_intelligence.workflow_resolver import (
                    build_grep_megapattern as _wf_mp,
                )
                from backend.orchestrator.agents.code_intelligence.data_platform_resolver import (
                    build_grep_megapattern as _dp_mp,
                )
                from backend.orchestrator.agents.code_intelligence.domain_resolver import (
                    build_grep_megapattern as _dom_mp,
                )
                from backend.orchestrator.agents.code_intelligence.compliance_resolver import (
                    build_grep_megapattern as _comp_mp,
                )
                from backend.orchestrator.agents.code_intelligence.frontend_shape_resolver import (
                    CONFIG_FILES_BY_FRAMEWORK,
                )

                async def _one_grep(label: str, mp_fn) -> tuple[str, list[str]]:
                    """Wrap one megapattern grep so a failure becomes an
                    empty result + a warning log, not a gather-killing
                    exception."""
                    try:
                        pattern = mp_fn()
                        lines = await loop.run_in_executor(
                            None, vcs.grep_repo, pattern,
                        )
                        logger.info(
                            "[code_intelligence] %s_grep: %d candidate lines",
                            label, len(lines),
                        )
                        return label, lines
                    except Exception as exc:
                        logger.warning(
                            "[code_intelligence] %s grep failed: %r",
                            label, exc,
                        )
                        return label, []

                # Per-service config-file fetches for frontend / workload
                # disambiguation.  Each batch is itself parallel (one
                # `read_file` per service+filename pair); the wrapping
                # coroutine just collates the results into a dict.

                _fe_dep_to_label = {
                    "next":          "next",
                    "nuxt":          "nuxt",
                    "@nuxt/kit":     "nuxt",
                    "astro":         "astro",
                    "@sveltejs/kit": "svelte",
                }

                async def _gather_frontend_configs() -> dict[str, tuple[str, str]]:
                    """One sandbox `find` over the union of every framework's
                    config filenames, then a targeted `read_file` only for
                    the file that actually exists under each service's path.

                    Old behaviour issued ~N×4 Contents API calls (most
                    returning 404) per repo; this issues 1 `find` + at most
                    N reads.
                    """
                    out: dict[str, tuple[str, str]] = {}
                    try:
                        _fe_candidates: list[tuple[str, str, str]] = []
                        for _name, _data in (parsed_service_data or {}).items():
                            if not isinstance(_data, dict):
                                continue
                            if (_data.get("language") or "").lower() not in {"javascript", "typescript"}:
                                continue
                            _lowered_deps = {k.lower() for k in (_data.get("dependencies") or {})}
                            _label = next(
                                (lbl for dep, lbl in _fe_dep_to_label.items()
                                 if dep in _lowered_deps),
                                "",
                            )
                            if _label:
                                _fe_candidates.append(
                                    (_name, _data.get("path") or _name, _label)
                                )

                        if not _fe_candidates:
                            logger.info(
                                "[code_intelligence] frontend_configs: 0 service(s) checked",
                            )
                            return out

                        # Union the per-framework filename sets so one find
                        # covers all framework-disambiguation candidates.
                        _all_fe_filenames: set[str] = set()
                        for _, _, _fw in _fe_candidates:
                            _all_fe_filenames.update(
                                CONFIG_FILES_BY_FRAMEWORK.get(_fw, ())
                            )
                        existing = await _find_existing_files(
                            vcs, repo_url, sorted(_all_fe_filenames),
                        )

                        async def _read_first(name: str, svc_path: str, framework: str):
                            svc_prefix = (svc_path.rstrip("/") + "/") if svc_path and svc_path != "." else ""
                            for fname in CONFIG_FILES_BY_FRAMEWORK[framework]:
                                candidate = svc_prefix + fname
                                if candidate in existing:
                                    try:
                                        txt = await asyncio.wait_for(
                                            vcs.read_file(repo_url, candidate), timeout=10,
                                        )
                                        if txt:
                                            return name, framework, txt
                                    except Exception:
                                        continue
                            # Root-level fallback when svc_prefix is empty
                            # (monolith) or the file lives at the repo root.
                            if svc_prefix:
                                for fname in CONFIG_FILES_BY_FRAMEWORK[framework]:
                                    if fname in existing:
                                        try:
                                            txt = await asyncio.wait_for(
                                                vcs.read_file(repo_url, fname), timeout=10,
                                            )
                                            if txt:
                                                return name, framework, txt
                                        except Exception:
                                            continue
                            return name, framework, ""

                        _fe_results = await asyncio.gather(
                            *[_read_first(*c) for c in _fe_candidates],
                            return_exceptions=True,
                        )
                        for _r in _fe_results:
                            if isinstance(_r, tuple):
                                _n, _fw, _txt = _r
                                out[_n] = (_fw, _txt)
                        logger.info(
                            "[code_intelligence] frontend_configs: "
                            "%d service(s) checked, %d config file(s) read",
                            len(_fe_candidates),
                            sum(1 for v in out.values() if v[1]),
                        )
                    except Exception as exc:
                        logger.warning(
                            "[code_intelligence] frontend config prefetch failed: %r", exc,
                        )
                    return out

                async def _gather_workload_configs() -> dict[str, dict[str, str]]:
                    """Same pattern as frontend_configs but for workload-kind
                    files (`serverless.yml`, `template.yaml`, `host.json`,
                    `function.json`, …).  One sandbox `find` + at most
                    N×K targeted reads where K is the count of files that
                    actually exist per service."""
                    out: dict[str, dict[str, str]] = {}
                    try:
                        _wk_candidates = [
                            (_n, (_d.get("path") if isinstance(_d, dict) else "") or _n)
                            for _n, _d in (parsed_service_data or {}).items()
                        ]
                        if not _wk_candidates:
                            logger.info(
                                "[code_intelligence] workload_configs: 0 service(s) have FaaS config",
                            )
                            return out

                        existing = await _find_existing_files(
                            vcs, repo_url, list(_WK_CONFIG_FILES),
                        )

                        async def _read_for_svc(name: str, svc_path: str):
                            found: dict[str, str] = {}
                            svc_prefix = (svc_path.rstrip("/") + "/") if svc_path and svc_path != "." else ""
                            for fname in _WK_CONFIG_FILES:
                                # Look for the file directly under the service
                                # first; fall back to repo root for monorepos
                                # that keep one shared serverless.yml at top.
                                paths = [svc_prefix + fname] if svc_prefix else []
                                paths.append(fname)
                                for full in paths:
                                    if full in existing:
                                        try:
                                            txt = await asyncio.wait_for(
                                                vcs.read_file(repo_url, full), timeout=10,
                                            )
                                            if txt:
                                                found[fname] = txt
                                                break
                                        except Exception:
                                            continue
                            return name, found

                        _wk_results = await asyncio.gather(
                            *[_read_for_svc(n, p) for n, p in _wk_candidates],
                            return_exceptions=True,
                        )
                        for _r in _wk_results:
                            if isinstance(_r, tuple):
                                _n, _files = _r
                                if _files:
                                    out[_n] = _files
                        logger.info(
                            "[code_intelligence] workload_configs: "
                            "%d service(s) have FaaS config (%d existing config file(s) overall)",
                            len(out), len(existing),
                        )
                    except Exception as exc:
                        logger.warning(
                            "[code_intelligence] workload_kind prefetch failed: %r", exc,
                        )
                    return out

                _phase2_t0 = asyncio.get_event_loop().time()
                _grep_results, frontend_configs, workload_configs = (
                    None, {}, {},
                )
                # gRPC client pattern megapattern — covers Go / Python /
                # Java / C# / Node code that instantiates a generated
                # `<X>ServiceClient`, `<X>Client`, or `<X>ServiceStub`.
                # Each match identifies the TARGET service whose
                # proto-generated client is being constructed.  Owning
                # service comes from the file path (longest-prefix-match
                # against `service.path`).
                #
                # POSIX ERE constraints (the megapattern runs through
                # BusyBox `grep -E` in the sandbox):
                #   * no `\b` — word boundary is unreliable in BusyBox
                #     (some builds parse it as bell `\x07`).
                #   * no `(?:...)` — non-capturing groups are PCRE-only.
                #   * no `\s` — use a literal `\(` only; the precise
                #     character-class boundary doesn't matter for *grep*
                #     (the Python re inside `_TARGET_RE` does the fine
                #     extraction).  The grep is intentionally coarse: it
                #     errs on the side of recall.
                _GRPC_CLIENT_PATTERN = "|".join([
                    # Go: `Service.NewProductCatalogServiceClient(conn)` /
                    # `pb.NewXClient(conn)`.  Two alternations cover the
                    # optional `Service` infix without `(?:Service)?`.
                    r"New[A-Z][A-Za-z0-9]+ServiceClient",
                    r"New[A-Z][A-Za-z0-9]+Client\(",
                    # Python: `demo_pb2_grpc.ProductCatalogServiceStub(channel)`
                    r"[A-Z][A-Za-z0-9]+ServiceStub\(",
                    # Java: `ProductCatalogServiceGrpc.newBlockingStub(channel)`
                    r"[A-Z][A-Za-z0-9]+ServiceGrpc\.",
                    # C# / Node: `new ProductCatalogService.ProductCatalogServiceClient(channel)`
                    # The first form (`...ServiceClient`) is already above; this
                    # catches the bare-Service constructor pattern.
                    r"[A-Z][A-Za-z0-9]+Service\.[A-Z][A-Za-z0-9]+ServiceClient",
                ])
                def _grpc_client_mp() -> str:
                    return _GRPC_CLIENT_PATTERN

                try:
                    _grep_results, frontend_configs, workload_configs = await asyncio.gather(
                        asyncio.gather(
                            _one_grep("cloud_sdk",       _cloud_sdk_mp),
                            _one_grep("workload_kind",   _wk_mp),
                            _one_grep("runtime_signals", _rs_mp),
                            _one_grep("observability",   _obs_mp),
                            _one_grep("integrations",    _int_mp),
                            _one_grep("workflow",        _wf_mp),
                            _one_grep("data_platform",   _dp_mp),
                            _one_grep("domain",          _dom_mp),
                            _one_grep("compliance",      _comp_mp),
                            _one_grep("grpc_client",     _grpc_client_mp),
                        ),
                        _gather_frontend_configs(),
                        _gather_workload_configs(),
                    )
                except Exception as exc:
                    logger.warning(
                        "[code_intelligence] phase-2 parallel gather failed: %r", exc,
                    )
                logger.info(
                    "[code_intelligence] phase-2 parallel detection: %.2fs",
                    asyncio.get_event_loop().time() - _phase2_t0,
                )

                _gmap = dict(_grep_results) if _grep_results else {}
                cloud_sdk_grep_lines       = _gmap.get("cloud_sdk",       [])
                workload_grep_lines        = _gmap.get("workload_kind",   [])
                runtime_signals_grep_lines = _gmap.get("runtime_signals", [])
                observability_grep_lines   = _gmap.get("observability",   [])
                integrations_grep_lines    = _gmap.get("integrations",    [])
                workflow_grep_lines        = _gmap.get("workflow",        [])
                data_platform_grep_lines   = _gmap.get("data_platform",   [])
                domain_grep_lines          = _gmap.get("domain",          [])
                compliance_grep_lines      = _gmap.get("compliance",      [])
                grpc_client_grep_lines     = _gmap.get("grpc_client",     [])

            # ── Direct file-presence probes for known data-platform artifacts ───
            # MUST run inside the sandbox lifetime — the previous placement
            # of this block was past the `async with vcs.sandbox(...)` exit,
            # so by probe time the resource group had been destroyed and
            # `vcs.clone_succeeded` had flipped to False (we saw exactly this
            # in the logs: "sandbox cleanup completed" followed by
            # "clone_succeeded=False" in the probe entry log).
            data_platform_file_presence: dict[str, bool] = {}
            logger.info(
                "[code_intelligence] data_platform file-presence probe: "
                "entering (clone_succeeded=%s)",
                getattr(vcs, "clone_succeeded", False),
            )
            if getattr(vcs, "clone_succeeded", False):
                try:
                    _probe_loop = asyncio.get_running_loop()
                    _probe_paths = [
                        "dbt_project.yml", "dbt_project.yaml", "profiles.yml",
                        "Snowfile",
                        "databricks.yml", "databricks.yaml",
                    ]
                    # Earlier attempts:
                    #   * Per-path `ls /repo/<file>` — busybox ls emits the
                    #     path to stdout when found, errors to stderr
                    #     otherwise; the adapter hardcodes exit_code=0 so
                    #     "file missing" and "WS dropped stdout" looked
                    #     identical.
                    #   * `python3 -c "exec(bytes.fromhex('...').decode())"`
                    #     building an os.path.exists map — same hex transport
                    #     as the working ci_cd detector, but this specific
                    #     invocation returned stdout_len=0 every time.  The
                    #     transport is content/state-dependent flaky enough
                    #     that chasing the specific failure mode isn't worth
                    #     the round-trips.
                    # A single `ls /repo` listing is the most robust read:
                    # one syscall, output is just filenames, nothing for
                    # the PTY to mangle, no shell features.  BusyBox ls
                    # defaults to one-column output for terminals — each
                    # filename gets its own line.
                    _ls_res = await _probe_loop.run_in_executor(
                        None,
                        lambda: vcs.exec(["ls", "/repo"], timeout=15),
                    )
                    _ls_raw = _ls_res.stdout or ""
                    _ansi_re = re.compile(r'\x1b(?:\[[0-9;?]*[A-Za-z]|[^\[])')
                    _ls_cleaned = re.sub(
                        r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '',
                        _ansi_re.sub('', _ls_raw),
                    )
                    # Split on any whitespace — busybox ls may emit
                    # multi-column output when the listing is short enough
                    # to fit on one screen.
                    _entries = {
                        token.strip()
                        for token in re.split(r"\s+", _ls_cleaned)
                        if token.strip()
                    }
                    for _p in _probe_paths:
                        data_platform_file_presence[_p] = _p in _entries
                    logger.info(
                        "[code_intelligence] data_platform file-presence probe: "
                        "%s (entries=%d stdout_len=%d)",
                        data_platform_file_presence,
                        len(_entries),
                        len(_ls_raw),
                    )
                except Exception as _exc:
                    logger.warning(
                        "[code_intelligence] data_platform file-presence probe "
                        "failed: %r", _exc,
                    )

            kompose_manifests: dict[str, str] = {}
            kompose_unresolved: list[str] = []
            kubernetes_manifests: dict[str, str] = {}
            manifest_source = "synthesise"
            iac_bundle = None  # set by the IaC-intelligence pre-pass below
            cloned = bool(getattr(vcs, "clone_succeeded", False))
            logger.warning(
                "[code_intelligence] manifest gate: clone_succeeded=%s has_compose=%s has_helm=%s has_k8s=%s",
                cloned,
                iac_flags.get("has_compose"), iac_flags.get("has_helm_chart"), iac_flags.get("has_kubernetes_manifests"),
            )
            if cloned and iac_flags.get("has_kubernetes_manifests"):
                # Repo already ships K8s manifests — use them verbatim, skip kompose.
                kubernetes_manifests = await self._load_existing_k8s_manifests(vcs)
                if kubernetes_manifests:
                    manifest_source = "existing_k8s"
                    # Parse Deployment env vars into tool_artifacts so the
                    # env-var wiring detector + Shape G see per-service env
                    # the same way they'd see compose-derived env.  Without
                    # this, having K8s manifests gives us NO downstream edge
                    # signal because the agent's per-service env source is
                    # `tool_artifacts["services"][svc]["config"]["environment"]`,
                    # which is only populated by compose / kompose.
                    try:
                        _k8s_svc_env = self._parse_k8s_env(kubernetes_manifests)
                        if _k8s_svc_env:
                            # NB: deliberately NOT `... or {}` — when
                            # tool_artifacts["services"] exists as an
                            # empty dict, that expression returns a
                            # fresh throwaway dict (empty-is-falsy) and
                            # every merge lands in the throwaway,
                            # detached from tool_artifacts.  Hit this
                            # bug on microservices-demo: env parsed 16
                            # Deployments but env-var wiring still saw
                            # 0 because the writes went nowhere.
                            if "services" not in tool_artifacts or tool_artifacts.get("services") is None:
                                tool_artifacts["services"] = {}
                            _existing = tool_artifacts["services"]
                            for _name, _env in _k8s_svc_env.items():
                                _slot = _existing.setdefault(_name, {})
                                _cfg = _slot.setdefault("config", {})
                                _env_now = _cfg.get("environment") or {}
                                if isinstance(_env_now, list):
                                    _env_now = {
                                        e.split("=", 1)[0].strip():
                                        e.split("=", 1)[1].strip() if "=" in e else ""
                                        for e in _env_now if e
                                    }
                                _env_now.update(_env)
                                _cfg["environment"] = _env_now
                            logger.info(
                                "[code_intelligence] existing_k8s: merged env "
                                "from %d Deployment(s) into tool_artifacts",
                                len(_k8s_svc_env),
                            )
                    except Exception as _exc:
                        logger.warning(
                            "[code_intelligence] existing_k8s env parse failed: %r",
                            _exc,
                        )
            elif (
                cloned
                and iac_flags.get("has_compose")
                and not iac_flags.get("has_helm_chart")
            ):
                kompose_manifests = await self._run_kompose(vcs)
                if kompose_manifests:
                    kompose_unresolved = self._scan_kompose_unresolved(kompose_manifests)
                    manifest_source = "kompose"
                    if kompose_unresolved:
                        logger.warning(
                            "[code_intelligence] kompose: %d service(s) need operator input before deploy: %s",
                            len(kompose_unresolved), kompose_unresolved,
                        )

            # ── IaC intelligence pre-pass (Module B readers + existing-IaC gate) ──
            # MUST run INSIDE the sandbox `async with` — the Module B readers
            # call vcs.read_file / vcs.find_files, which only work while the
            # clone / resource group is alive.  A placement past the sandbox
            # exit silently returns empty files, so Module B produces nothing
            # and only Module A (in-memory dep map) contributes — exactly the
            # gotcha documented for the data-platform probe above.  The bundle
            # is consumed later in _assemble_report (host-side); Module A runs
            # there too, against the authoritative aggregated `dependencies`.
            try:
                from backend.orchestrator.agents.code_intelligence import iac_intelligence
                iac_bundle = await iac_intelligence.run(vcs, repo_url)
                logger.info(
                    "[code_intelligence] iac_intelligence: counts=%s existing_iac=%s systems=%s",
                    iac_bundle.counts, iac_bundle.has_existing_iac,
                    iac_bundle.existing_iac_systems,
                )
            except Exception as _e:
                logger.warning("[code_intelligence] iac_intelligence failed: %r", _e)
                from backend.orchestrator.agents.code_intelligence.iac_intelligence import (
                    IacIntelligenceBundle,
                )
                iac_bundle = IacIntelligenceBundle()

        report = self._assemble_report(
            prefetched_meta, tool_artifacts, parsed_service_data, cicd_data, iac_flags,
            ast_facts=ast_facts,
            scip_facts=scip_facts,
            config_facts=config_facts,
            edge_facts=edge_facts,
            route_facts=route_facts,
            storage_facts=storage_facts,
            cloud_sdk_grep_lines=cloud_sdk_grep_lines,
            iac_bundle=iac_bundle,
            frontend_configs=frontend_configs,
            workload_grep_lines=workload_grep_lines,
            workload_configs=workload_configs,
            runtime_signals_grep_lines=runtime_signals_grep_lines,
            observability_grep_lines=observability_grep_lines,
            integrations_grep_lines=integrations_grep_lines,
            workflow_grep_lines=workflow_grep_lines,
            data_platform_grep_lines=data_platform_grep_lines,
            domain_grep_lines=domain_grep_lines,
            compliance_grep_lines=compliance_grep_lines,
            grpc_client_grep_lines=grpc_client_grep_lines,
            data_platform_file_presence=data_platform_file_presence,
        )
        updates: dict[str, Any] = {"manifest_source": manifest_source}
        if kompose_manifests:
            updates["kompose_manifests"] = kompose_manifests
        if kompose_unresolved:
            updates["kompose_unresolved"] = kompose_unresolved
        if kubernetes_manifests:
            updates["kubernetes_manifests"] = kubernetes_manifests
        # Project the existing-IaC detection onto the report so the
        # iac_generator can gate on `has_existing_iac` the same way it
        # already gates on Dockerfile/K8s presence.
        if iac_bundle and getattr(iac_bundle, "has_existing_iac", False):
            updates["has_existing_iac"]    = True
            updates["existing_iac_paths"]  = list(iac_bundle.existing_iac_paths)
            updates["existing_iac_systems"]= list(iac_bundle.existing_iac_systems)
        report = report.model_copy(update=updates)

        # ── LLM enrichment of Layer-1 residuals (best-effort) ────────────────
        # Annotates the SEPARATE tagged fields only (inferred_saas,
        # review_env_var_suggestions); the deterministic buckets are
        # untouched.  No LLM key / any error → no-op.  Surfaced to the
        # user in the frontend for validation.
        try:
            from backend.orchestrator.agents.code_intelligence.llm_enrichment import (
                enrich_report,
            )
            await enrich_report(report)
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] llm enrichment skipped: %r", _exc,
            )

        self._save_normalized_output(report, repo_url)
        return {"architecture_report": report}

    def _classify_architecture(
        self,
        services: list,
        edges: list,
        messaging: list,
        ext_svcs: list,
    ) -> ArchitectureType:
        """Evidence-based architecture classification.

        Reads `ServiceKind` (populated by Phase-2 resolvers) AND structural
        signals (port presence, build_output_dir, framework names).  The
        enum's vocabulary is intentionally small (MONOLITH /
        MICROSERVICES / SERVERLESS / STATIC / UNKNOWN) — finer topology
        lives in `messaging_topology` and `services_edges`.

        Buckets used here:
          * static     — STATIC_SITE, SSR_APP  (deploy as assets, no container)
          * serverless — FUNCTION, CRON_JOB, BATCH_JOB
          * server     — SERVICE, WORKER, WEBSOCKET, GRPC, ML_INFERENCE
          * excluded   — MOBILE_CLIENT, DESKTOP_CLIENT  (no infra at all)

        A two-service repo with one SPA frontend + one Express backend is
        treated as MONOLITH, NOT microservices — the backend is monolithic,
        the SPA is a *deployment-shape* concern that the per-service
        platform handles.  Microservices requires either ≥3 deployable
        backends OR ≥2 backends with at least one inter-backend edge.
        """
        # Lazy-import to keep module-load cheap and tolerate older snapshots.
        try:
            from backend.shared.schemas.pipeline_state import ServiceKind
            _SK = ServiceKind
            _STATIC_KINDS     = {_SK.STATIC_SITE, _SK.SSR_APP}
            _SERVERLESS_KINDS = {_SK.FUNCTION, _SK.CRON_JOB, _SK.BATCH_JOB}
            _SERVER_KINDS     = {_SK.SERVICE, _SK.WORKER, _SK.WEBSOCKET,
                                 _SK.GRPC, _SK.ML_INFERENCE}
            _EXCLUDED_KINDS   = {_SK.MOBILE_CLIENT, _SK.DESKTOP_CLIENT}
        except Exception:
            _STATIC_KINDS = _SERVERLESS_KINDS = _SERVER_KINDS = _EXCLUDED_KINDS = set()

        if not services:
            return ArchitectureType.UNKNOWN

        # Drop excluded services from the topology entirely — a mobile app
        # in the repo shouldn't influence the backend architecture label.
        deployable = [s for s in services
                      if getattr(s, "kind", None) not in _EXCLUDED_KINDS]
        if not deployable:
            return ArchitectureType.UNKNOWN

        static_count     = sum(1 for s in deployable
                               if getattr(s, "kind", None) in _STATIC_KINDS)
        serverless_count = sum(1 for s in deployable
                               if getattr(s, "kind", None) in _SERVERLESS_KINDS)
        server_count     = sum(1 for s in deployable
                               if getattr(s, "kind", None) in _SERVER_KINDS)
        backend_count    = serverless_count + server_count

        # ── Pure-shape buckets first ──────────────────────────────────
        # Only static frontends present → STATIC.
        if static_count > 0 and backend_count == 0:
            return ArchitectureType.STATIC

        # Only FaaS-shaped services present → SERVERLESS.
        if serverless_count > 0 and server_count == 0 and static_count == 0:
            return ArchitectureType.SERVERLESS

        # ── Single-unit fallback (legacy heuristics for unset kinds) ──
        if len(deployable) == 1:
            s = deployable[0]
            fw    = (getattr(s, "framework", "") or "").lower()
            ports = getattr(s, "exposed_ports", None) or []
            bod   = (getattr(s, "build_output_dir", "") or "").strip()
            if any(k in fw for k in (
                "serverless", "lambda", "aws-sam", " sam", "chalice",
                "azure-functions", "cloud-functions", "cloud functions",
                "faas", "vercel", "netlify-functions",
            )):
                return ArchitectureType.SERVERLESS
            web_static_fw = any(k in fw for k in (
                "react", "vue", "angular", "svelte", "next", "nuxt",
                "gatsby", "astro", "vite", "jekyll", "hugo", "eleventy",
                "static",
            ))
            if bod and web_static_fw and not ports:
                return ArchitectureType.STATIC
            return ArchitectureType.MONOLITH

        # ── Multi-unit ────────────────────────────────────────────────
        # SPA + 1 backend (the classic two-tier shape) is NOT microservices.
        # The backend is monolithic; the SPA is a deployment-shape concern
        # that `service_platforms[front-end] = s3_cloudfront` already covers.
        if static_count >= 1 and backend_count <= 1:
            return ArchitectureType.MONOLITH

        # Microservices: ≥3 backends OR ≥2 backends connected by an edge
        # (we don't filter edges by participant kind here — any A→B
        # between non-excluded services counts as inter-backend topology
        # for the label).
        if backend_count >= 3:
            return ArchitectureType.MICROSERVICES
        if backend_count >= 2 and (edges or messaging):
            return ArchitectureType.MICROSERVICES

        # ≥2 deployable but no inter-service signal → still monolithic in
        # spirit (e.g. two CLI tools + no edges, or 1 SPA + 0 backend +
        # 1 cron-only service which already returned SERVERLESS above).
        return ArchitectureType.MONOLITH

    def _extract_tool_json_artifacts(
        self,
        result: dict,
        prefetched: "dict[str, str] | None" = None,
    ) -> dict[str, Any]:
        """Collect JSON artifacts emitted by tools so we can merge missing report fields.

        Checks two sources (first-wins per key):
        1. Structural prefetch results (extract_service_definitions, etc.) — these are the
           authoritative skeleton produced before the LLM ran.
        2. ToolMessages inside result["messages"] — produced by tools the LLM called.
        """
        artifacts: dict[str, Any] = {}

        def _try_load_json(text: Any) -> dict[str, Any] | list[Any] | None:
            if not isinstance(text, str):
                return None
            raw = text.strip()
            if not raw or raw.startswith("unavailable:"):
                return None
            for candidate in (raw, re.sub(r"```(?:json)?\s*|\s*```", "", raw).strip()):
                for parser in (json.loads, yaml.safe_load):
                    try:
                        parsed = parser(candidate)
                        if isinstance(parsed, (dict, list)):
                            return parsed
                    except Exception:
                        continue
            return None

        _ARTIFACT_KEYS = (
            "services_edges", "depends_on_edges", "external_services",
            "service_count", "service_names", "service_paths", "dockerfile_map",
            "services", "discovered_services", "monorepo_kind",
            "discovery_confidence",
        )

        # 1. Pull from structural prefetch first (highest trust)
        for tool_name in (STRUCTURAL_PREFETCH_TOOLS if prefetched else []):
            raw = (prefetched or {}).get(tool_name, "")
            parsed = _try_load_json(raw)
            if isinstance(parsed, dict):
                for key in _ARTIFACT_KEYS:
                    if key in parsed and key not in artifacts:
                        artifacts[key] = parsed[key]

        # 2. Pull from LLM ToolMessages (may enrich or fill gaps)
        for msg in result.get("messages", []) or []:
            parsed = _try_load_json(getattr(msg, "content", ""))
            if isinstance(parsed, dict):
                for key in _ARTIFACT_KEYS:
                    if key in parsed and key not in artifacts:
                        artifacts[key] = parsed[key]

        # 3. Parse syft SBOM packages for deterministic dependency population.
        #    get_dependencies returns [{name, version, type}, ...] as a JSON array.
        raw_deps = (prefetched or {}).get("get_dependencies", "")
        if raw_deps and not raw_deps.startswith("Syft not available"):
            deps_parsed = _try_load_json(raw_deps)
            if isinstance(deps_parsed, list) and deps_parsed:
                artifacts["sbom_packages"] = deps_parsed
                logger.info("[code_intelligence] sbom_packages: %d packages loaded", len(deps_parsed))
            else:
                logger.warning("[code_intelligence] sbom_packages: _try_load_json failed on get_dependencies (raw[:100]=%r)", raw_deps[:100])
        elif raw_deps:
            logger.info("[code_intelligence] sbom_packages: syft not available (clone_succeeded=False)")

        logger.info(
            "[code_intelligence] tool_artifacts: service_names=%d sbom=%d edges=%d ext_svcs=%d",
            len(artifacts.get("service_names") or []),
            len(artifacts.get("sbom_packages") or []),
            len(artifacts.get("services_edges") or []) + len(artifacts.get("depends_on_edges") or []),
            len(artifacts.get("external_services") or []),
        )

        return artifacts

    # ------------------------------------------------------------------
    # Debug helpers
    # ------------------------------------------------------------------

    def _save_normalized_output(self, report: "ArchitectureReport", repo_url: str) -> None:
        """Save post-normalization ArchitectureReport for debugging."""
        try:
            project_root = Path(__file__).resolve().parents[4]
            output_dir = project_root / "debug_output" / "code_intelligence"
            output_dir.mkdir(parents=True, exist_ok=True)
            repo_slug = re.sub(r"[^\w-]", "_", repo_url.rstrip("/").split("/")[-1] or "unknown_repo")
            timestamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%d_%H%M%S")
            output_file = output_dir / f"{timestamp}_{repo_slug}_normalized.json"
            with open(output_file, "w", encoding="utf-8") as fh:
                json.dump(report.model_dump(), fh, indent=2, ensure_ascii=False)
            logger.info("[code_intelligence] normalized report saved → %s", output_file)
        except Exception as exc:
            logger.warning("[code_intelligence] could not save normalized output: %s", exc)


    async def _detect_iac_flags(
        self,
        vcs: "BaseVCSAdapter",
        repo_url: str,
    ) -> dict[str, bool]:
        """Detect Helm, Terraform, docker-compose, and existing K8s manifests."""
        has_helm_chart          = False
        has_terraform           = False
        has_compose             = False
        has_kubernetes_manifests = False

        if getattr(vcs, "clone_succeeded", False):
            loop = asyncio.get_running_loop()
            # Replaced the previous hex-wrapped inline Python script (which
            # was silently returning empty stdout on real runs, blocking K8s
            # manifest detection cascading into env-var wiring / Shape G).
            # The script grew large enough — substring catch + content
            # fallback — to plausibly exceed ACI exec's command-string
            # capacity; even within capacity it produced zero output with
            # no error trail, indicating a transport-layer regression.
            #
            # The replacement uses a sequence of small, proven exec primitives
            # (`find` + `ls`) — same pattern that the data_platform
            # file-presence detector already uses reliably.  Each call is
            # 3 whitespace-clean tokens; busybox find on Alpine handles
            # `-name` + `-type` natively.  Trading a few more execs for
            # determinism.

            async def _find_any(args: list[str], timeout: int = 15) -> bool:
                """True if `find`/`ls ARGS` actually matched a path.

                CRITICAL: ACI `exec` returns a COMBINED PTY stream (stdout+stderr)
                and hardcodes exit_code=0, so a failed `ls`/`find` writes its error
                ("ls: cannot access …: No such file or directory") into stdout —
                which a naive `bool(stdout.strip())` would count as a match,
                spuriously flipping has_compose / has_kubernetes_manifests / etc.
                to True on repos that ship none of them.

                A genuine hit emits an absolute path line under `/repo/`; error
                lines start with the tool name (`ls:`, `find:`). So we only accept
                a line that, after stripping ANSI, starts with `/repo/`.
                """
                try:
                    res = await loop.run_in_executor(
                        None, lambda: vcs.exec(args, timeout=timeout),
                    )
                except Exception:
                    return False
                for line in (res.stdout or "").splitlines():
                    s = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", line).strip()
                    if s.startswith("/repo/"):
                        return True
                return False

            # ── Helm: any Chart.yaml anywhere in the repo ──────────────────
            has_helm_chart = await _find_any(
                ["find", "/repo", "-name", "Chart.yaml", "-type", "f"],
            )

            # ── Terraform: any .tf file in the repo ─────────────────────────
            has_terraform = await _find_any(
                ["find", "/repo", "-name", "*.tf", "-type", "f"],
            )

            # ── Compose: docker-compose.{yml,yaml} at the root ─────────────
            has_compose = (
                await _find_any(["ls", "/repo/docker-compose.yml"], 10)
                or await _find_any(["ls", "/repo/docker-compose.yaml"], 10)
            )

            # ── K8s manifests ──────────────────────────────────────────────
            # Phase 1: try exact-name candidate dirs.  microservices-demo
            # uses `kubernetes-manifests/` (the hyphenated variant); GCP-
            # style repos use `release/`, `kustomize/`, `helm-chart/`.
            _K8S_EXACT_DIRS = [
                "kubernetes-manifests", "k8s-manifests", "kustomize-manifests",
                "k8s", "kubernetes", "manifests", "kube", "deploy",
                "release", "kustomize", "helm-chart", "charts",
                "overlays", "base",
            ]
            for _d in _K8S_EXACT_DIRS:
                if await _find_any(
                    ["find", f"/repo/{_d}", "-name", "*.yaml", "-type", "f"],
                    10,
                ):
                    has_kubernetes_manifests = True
                    break
                if await _find_any(
                    ["find", f"/repo/{_d}", "-name", "*.yml", "-type", "f"],
                    10,
                ):
                    has_kubernetes_manifests = True
                    break

            # Phase 2: substring catch for any top-level dir whose name
            # contains manifest/k8s/kubernetes/kustomize but wasn't in the
            # exact list above (e.g. `app-manifests/`, `infra-k8s/`).
            if not has_kubernetes_manifests:
                try:
                    ls_res = await loop.run_in_executor(
                        None, lambda: vcs.exec(["ls", "/repo"], timeout=10),
                    )
                    _entries = re.split(r"\s+", ls_res.stdout or "")
                    _exact_set = set(_K8S_EXACT_DIRS)
                    for _entry in _entries:
                        _entry = _entry.strip()
                        if not _entry or _entry in _exact_set:
                            continue
                        _el = _entry.lower()
                        if not any(
                            kw in _el for kw in
                            ("manifest", "k8s", "kubernetes", "kustomize")
                        ):
                            continue
                        if await _find_any(
                            ["find", f"/repo/{_entry}",
                             "-name", "*.yaml", "-type", "f"], 10,
                        ):
                            has_kubernetes_manifests = True
                            break
                        if await _find_any(
                            ["find", f"/repo/{_entry}",
                             "-name", "*.yml", "-type", "f"], 10,
                        ):
                            has_kubernetes_manifests = True
                            break
                except Exception as exc:
                    logger.warning(
                        "[code_intelligence] iac_flags substring catch failed: %s",
                        exc,
                    )

            logger.info(
                "[code_intelligence] iac_flags decoded: helm=%s tf=%s "
                "compose=%s kubernetes=%s",
                has_helm_chart, has_terraform, has_compose,
                has_kubernetes_manifests,
            )
        else:
            sem = asyncio.Semaphore(3)

            async def _probe(pattern: str) -> bool:
                async with sem:
                    try:
                        files = await asyncio.wait_for(
                            vcs.find_files(repo_url, pattern), timeout=10
                        )
                        return bool(files)
                    except Exception:
                        return False

            has_helm_chart, has_terraform, has_compose = await asyncio.gather(
                _probe("Chart.yaml"), _probe("*.tf"), _probe("docker-compose.yml")
            )

        logger.info(
            "[code_intelligence] iac_flags: helm=%s terraform=%s compose=%s kubernetes=%s",
            has_helm_chart, has_terraform, has_compose, has_kubernetes_manifests,
        )
        return {
            "has_helm_chart":           has_helm_chart,
            "has_terraform":            has_terraform,
            "has_compose":              has_compose,
            "has_kubernetes_manifests": has_kubernetes_manifests,
        }

    async def _run_kompose(self, vcs: "BaseVCSAdapter") -> dict[str, str]:
        """Run kompose convert in the sandbox and return {filename: yaml_content}.

        Uses small chunked payloads because ACI exec/PTY can corrupt large
        compressed blobs.
        """
        loop = asyncio.get_running_loop()

        _ansi_re = re.compile(
            r'\x1b(?:'
            r'\[[\x20-\x3f]*[\x40-\x7e]'
            r'|[\x20-\x2f]+[\x40-\x7e]'
            r'|\][^\x07\x1b]*(?:\x07|\x1b\\)'
            r'|[P\^_X][^\x1b]*\x1b\\'
            r'|[@-~]'
            r')'
        )

        def _clean(raw: str) -> str:
            cleaned = _ansi_re.sub("", raw or "")
            # Keep newlines because chunk parsing uses line-like markers.
            return re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7fï¿½]', '', cleaned)

        # ACI exec splits the joined command on spaces and does NOT run a
        # shell, so pipes/redirects don't work.  Instead: write the script to
        # /tmp via a space-free `python3 -c` expression (whose argument is
        # then a single argv token), then execute it with `python3 PATH`.
        async def _run_py(script: str, *, path: str, timeout: int) -> str:
            # Hex transport, chunked.  ACI's `execute_command` rejects
            # command strings > ~2 KB (silent failure: the file simply
            # never gets written, then the second `python3 path` exec
            # returns "[Errno 2] No such file or directory").  Stream
            # the script in 512-byte raw chunks (1024 hex chars +
            # wrap ≈ 1100-char command per call).
            CHUNK_RAW_BYTES = 512
            await loop.run_in_executor(
                None, lambda: vcs.exec(
                    ["python3", "-c", f"open('{path}','wb').write(b'')"],
                    timeout=15,
                ),
            )
            _b = script.encode()
            for _i in range(0, len(_b), CHUNK_RAW_BYTES):
                _hex_chunk = _b[_i:_i + CHUNK_RAW_BYTES].hex()
                _wexpr = (
                    f"open('{path}','ab').write(bytes.fromhex('{_hex_chunk}'))"
                )
                await loop.run_in_executor(
                    None, lambda e=_wexpr: vcs.exec(
                        ["python3", "-c", e], timeout=15,
                    ),
                )
            res = await loop.run_in_executor(
                None, lambda: vcs.exec(["python3", path], timeout=timeout)
            )
            return res.stdout or ""

        # One unified script: load .env, seed missing vars, run kompose, then
        # emit every generated yaml as base64 split into short lines.  Single
        # exec call (avoids per-file ACI WebSocket overhead) and short lines
        # (160 b64 chars + 4-char marker fits well under any PTY width, so
        # nothing wraps mid-chunk).  Each chunk carries a length prefix so we
        # can detect any chunk that lost or gained a character in transit.
        #
        # Compose ${VAR} references that Docker Compose normally resolves
        # from .env are loaded here too — kompose only reads the process
        # environment.  Anything still unresolved gets a context-aware
        # fallback ('8080' for port-like uses, 'placeholder' otherwise) so
        # specs like ${VAR}:/hostfs:ro don't collapse to :/hostfs:ro.
        run_script = "\n".join([
            "import subprocess,glob,json,base64,sys,os,shutil,re as _re",
            "cf=next((f for f in ['/repo/docker-compose.yml','/repo/docker-compose.yaml'] if os.path.exists(f)), None)",
            "os.makedirs('/tmp/k8s', exist_ok=True)",
            "if cf and shutil.which('kompose'):",
            " env=dict(os.environ)",
            " cf_dir=os.path.dirname(cf)",
            " for _en in ['.env','.env.example','.env.template']:",
            "  _ep=os.path.join(cf_dir,_en)",
            "  if not os.path.exists(_ep): continue",
            "  for _ln in open(_ep, errors='replace'):",
            "   _ln=_ln.strip()",
            "   if not _ln or _ln.startswith('#') or '=' not in _ln: continue",
            "   if _ln.startswith('export '): _ln=_ln[7:]",
            "   _k,_,_v=_ln.partition('=')",
            "   env.setdefault(_k.strip(), _v.strip().strip('\"').strip(\"'\"))",
            "  break",
            " _text=open(cf).read()",
            " _pv=set()",
            " for _ln in _text.splitlines():",
            "  if 'port' in _ln.lower():",
            "   _pv.update(_re.findall(r'\\$\\{([A-Za-z_][A-Za-z0-9_]*)(?::[^}]*)?\\}', _ln))",
            " for v in set(_re.findall(r'\\$\\{([A-Za-z_][A-Za-z0-9_]*)(?::[^}]*)?\\}', _text)):",
            "  env.setdefault(v, '8080' if v in _pv else 'placeholder')",
            " try:",
            "  subprocess.run(['kompose','convert','-f',cf,'--out','/tmp/k8s/'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90, env=env)",
            " except Exception:",
            "  pass",
            "w=sys.stdout.write",
            "for f in sorted(glob.glob('/tmp/k8s/*.yaml')):",
            " name=os.path.basename(f)",
            " try:",
            # HEX (not std-b64): ACI strips `+` from std-b64 chunks
            # mid-flight, producing length-mismatch failures on every
            # YAML whose b64 contained a `+`.  Alphabet `[0-9a-f]` only.
            "  data=open(f,'rb').read().hex()",
            " except Exception as exc:",
            "  w('!ERR '+name+' '+str(exc)[:120]+'\\n');continue",
            " w('!FIL '+name+' '+str(len(data))+'\\n')",
            " for i in range(0, len(data), 160):",
            "  ck=data[i:i+160]",
            "  w('!CHK '+str(len(ck))+' '+ck+'\\n')",
            "w('!END\\n')",
            "sys.stdout.flush()",
        ])

        def _parse_chunks(raw: str) -> tuple[dict[str, str], set[str]]:
            """Parse the !FIL / !CHK / !END stream.

            Returns (loaded_manifests, failed_names).  A file is added to
            `failed` if any of its chunks had a length mismatch, the final
            joined hex didn't match the declared length, or the hex decode
            raised — i.e. anything the caller might want to retry.
            """
            out: dict[str, str] = {}
            failed: set[str] = set()
            cur_name: str | None = None
            cur_expected: int = 0
            cur_chunks: list[str] = []
            cur_bad: bool = False

            def commit() -> None:
                nonlocal cur_name, cur_expected, cur_chunks, cur_bad
                if cur_name is None:
                    return
                name = cur_name
                if cur_bad:
                    failed.add(name)
                else:
                    joined = "".join(cur_chunks)
                    if len(joined) != cur_expected:
                        logger.warning(
                            "[code_intelligence] kompose: %s length mismatch (got=%d expected=%d)",
                            name, len(joined), cur_expected,
                        )
                        failed.add(name)
                    else:
                        try:
                            # Hex decode (script now emits .hex() chunks).
                            out[name] = bytes.fromhex(joined).decode(
                                "utf-8", errors="replace",
                            )
                        except Exception as exc:
                            logger.warning(
                                "[code_intelligence] kompose: decode failed for %s: %s",
                                name, exc,
                            )
                            failed.add(name)
                cur_name, cur_expected, cur_chunks, cur_bad = None, 0, [], False

            for line in raw.splitlines():
                if line.startswith("!FIL "):
                    commit()
                    parts = line[5:].rsplit(" ", 1)
                    if len(parts) == 2 and parts[1].isdigit():
                        cur_name = parts[0]
                        cur_expected = int(parts[1])
                elif line.startswith("!CHK ") and cur_name is not None and not cur_bad:
                    parts = line[5:].split(" ", 1)
                    if len(parts) != 2 or not parts[0].isdigit():
                        continue
                    expected_len, chunk = int(parts[0]), parts[1]
                    chunk = re.sub(r'[^0-9a-fA-F]', '', chunk)
                    if len(chunk) != expected_len:
                        logger.warning(
                            "[code_intelligence] kompose: %s chunk length mismatch (got=%d expected=%d)",
                            cur_name, len(chunk), expected_len,
                        )
                        # Mark the file as bad but keep parsing so we still
                        # see the !FIL marker for the *next* file.
                        cur_bad = True
                        continue
                    cur_chunks.append(chunk)
                elif line.startswith("!ERR "):
                    logger.warning("[code_intelligence] kompose: file error: %s", line[5:])
                elif line.startswith("!END"):
                    commit()
                    break
            commit()
            return out, failed

        try:
            stdout = await _run_py(run_script, path="/tmp/kompose_run.py", timeout=300)
            raw = _clean(stdout)

            if "!END" not in raw:
                logger.warning(
                    "[code_intelligence] kompose: missing END marker (stdout_len=%d, tail=%r)",
                    len(raw),
                    raw[-400:],
                )
                return {}

            manifests, failed = _parse_chunks(raw)

            # Single retry pass for files corrupted on the first run.  Same
            # corruption rate compounds, so total loss drops from ~15% to ~2%.
            # Files are still in /tmp/k8s/ from the first run — just re-emit.
            if failed:
                logger.warning(
                    "[code_intelligence] kompose: retrying %d corrupted file(s): %s",
                    len(failed), sorted(failed),
                )
                retry_script = "\n".join([
                    "import os,sys,json",
                    f"names={json.dumps(sorted(failed))}",
                    "w=sys.stdout.write",
                    "for name in names:",
                    " path=os.path.join('/tmp/k8s', name)",
                    " try:",
                    # Hex (matches the main pass) — no `+` for ACI to strip.
                    "  data=open(path,'rb').read().hex()",
                    " except Exception as exc:",
                    "  w('!ERR '+name+' '+str(exc)[:120]+'\\n');continue",
                    " w('!FIL '+name+' '+str(len(data))+'\\n')",
                    " for i in range(0, len(data), 160):",
                    "  ck=data[i:i+160]",
                    "  w('!CHK '+str(len(ck))+' '+ck+'\\n')",
                    "w('!END\\n')",
                    "sys.stdout.flush()",
                ])
                try:
                    retry_stdout = await _run_py(
                        retry_script, path="/tmp/kompose_retry.py", timeout=120
                    )
                    retry_raw = _clean(retry_stdout)
                    if "!END" in retry_raw:
                        recovered, still_failed = _parse_chunks(retry_raw)
                        manifests.update(recovered)
                        if still_failed:
                            logger.warning(
                                "[code_intelligence] kompose: still corrupted after retry: %s",
                                sorted(still_failed),
                            )
                    else:
                        logger.warning(
                            "[code_intelligence] kompose: retry produced no END marker (tail=%r)",
                            retry_raw[-400:],
                        )
                except Exception as exc:
                    logger.warning("[code_intelligence] kompose retry failed: %s", exc)

            logger.info("[code_intelligence] kompose: %d manifest files loaded", len(manifests))
            return manifests

        except Exception as exc:
            logger.warning("[code_intelligence] kompose run failed: %s", exc)
            return {}

    def _parse_k8s_env(self, manifests: dict[str, str]) -> dict[str, dict[str, str]]:
        """Walk loaded K8s manifests and extract per-Deployment env vars.

        Returns { deployment_name: { env_var_name: env_var_value } }.

        Sources within each Deployment/StatefulSet/DaemonSet/Job:
          * spec.template.spec.containers[*].env[*].value
          * spec.template.spec.containers[*].env[*].valueFrom.fieldRef.fieldPath
            (records the source as a sentinel marker; the value isn't
            statically known but the env-var NAME is — which is exactly
            what env-var wiring and Shape G key off).
        Skips env entries with `valueFrom.secretKeyRef` / `configMapKeyRef`
        for the value (still records the name).

        Used to bridge "existing K8s manifests" → the per-service env data
        that env-var wiring + Shape G read from `tool_artifacts["services"]`.
        Without this, repos that ship K8s manifests (microservices-demo,
        many GCP samples) produce zero env-based edges.
        """
        out: dict[str, dict[str, str]] = {}
        _KINDS = {"Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob"}
        for _filename, _content in (manifests or {}).items():
            _cs = str(_content)
            try:
                _docs = list(yaml.safe_load_all(_cs))
            except Exception:
                _docs = []
                # Fallback path: this is almost certainly a Helm template
                # (the `_load_existing_k8s_manifests` heuristic doesn't
                # gate by file kind, just by directory).  Helm's
                # `{{ .Values.X }}` substitutions are NOT valid YAML and
                # yaml.safe_load_all blows up before we get to extract
                # anything.  But the env-var NAMES we care about are
                # plain strings — they don't use Helm interpolation —
                # so we can salvage them with a focused regex over the
                # raw text.  This won't recover the Deployment name (we
                # use the FILENAME instead) but the env wiring detector
                # only needs (service_name, env_var_names) and that's
                # exactly what this path produces.
                #
                # Helm templates aren't valid YAML — `{{ .Values.X }}`
                # is a syntax error to safe_load_all.  Salvage env-var
                # NAMES via a regex pass over the raw text.  The wiring
                # detector only needs the env-var name (the prefix
                # determines the target service), not the value, so we
                # don't need to render the template.
                #
                # Match: `- name: UPPERCASE_WITH_UNDERSCORES` anywhere
                # in the file.  The UPPERCASE filter naturally excludes
                # container names (lowercase/kebab) and `name: Deployment`
                # metadata.name etc. (mixed case).  Conservative line
                # filter to skip obvious non-env contexts: must NOT be
                # under `metadata:` or `selector:` at the line's
                # indentation level.
                _name_re = re.compile(
                    r'^\s+-\s+name:\s+([A-Z][A-Z0-9_]+)\s*$',
                    re.MULTILINE,
                )
                # Filename without extension → service name guess.  For
                # Helm chart templates that's e.g. `checkoutservice` from
                # `checkoutservice.yaml`.
                _svc_name = os.path.splitext(_filename)[0]
                _env_map = out.setdefault(_svc_name, {})
                for _nm in _name_re.findall(_cs):
                    # Filter out obviously-not-env-var common keywords
                    # that share the uppercase shape.
                    if _nm in (
                        "ALL", "POSIX", "TCP", "UDP", "HTTP", "HTTPS",
                        "GRPC", "STDOUT", "STDERR",
                    ):
                        continue
                    _env_map.setdefault(_nm, "")
                continue  # fallback handled the file end-to-end
            for _doc in _docs:
                if not isinstance(_doc, dict):
                    continue
                if _doc.get("kind") not in _KINDS:
                    continue
                _name = ((_doc.get("metadata") or {}).get("name") or "").strip()
                if not _name:
                    continue
                # CronJob nests Job→Deployment; the env path differs.
                _kind = _doc.get("kind")
                if _kind == "CronJob":
                    _tmpl = (((_doc.get("spec") or {}).get("jobTemplate") or {})
                             .get("spec") or {}).get("template") or {}
                else:
                    _tmpl = (_doc.get("spec") or {}).get("template") or {}
                _containers = ((_tmpl.get("spec") or {}).get("containers")) or []
                if not isinstance(_containers, list):
                    continue
                _env_map = out.setdefault(_name, {})
                for _c in _containers:
                    if not isinstance(_c, dict):
                        continue
                    _env_list = _c.get("env") or []
                    if not isinstance(_env_list, list):
                        continue
                    for _e in _env_list:
                        if not isinstance(_e, dict):
                            continue
                        _ek = (_e.get("name") or "").strip()
                        if not _ek:
                            continue
                        # Resolve the value: literal `value` first, then
                        # valueFrom fieldRef (still useful — the env-var
                        # NAME is what wiring detection keys off, not the
                        # value).  Secret/configMap refs leave value="".
                        if "value" in _e and _e["value"] is not None:
                            _env_map[_ek] = str(_e["value"])
                        elif "valueFrom" in _e:
                            _vf = _e["valueFrom"] or {}
                            if isinstance(_vf, dict):
                                _fr = _vf.get("fieldRef") or {}
                                if isinstance(_fr, dict) and _fr.get("fieldPath"):
                                    _env_map[_ek] = f"<fieldRef:{_fr['fieldPath']}>"
                                else:
                                    _env_map.setdefault(_ek, "")
                            else:
                                _env_map.setdefault(_ek, "")
                        else:
                            _env_map.setdefault(_ek, "")
        return out

    def _scan_kompose_unresolved(self, manifests: dict[str, str]) -> list[str]:
        """Return Deployment/StatefulSet/DaemonSet/Job names whose images or
        volume sources still contain the placeholders we seeded to make kompose
        parse — those can't be deployed without operator input.

        Detects:
          - container.image starting with 'placeholder' or '8080' (or pure 'placeholder'/'8080')
          - container.image with ':placeholder' or ':8080' tag
          - volumes[*].hostPath.path == 'placeholder'
          - volumes[*].persistentVolumeClaim.claimName == 'placeholder'
        """
        bad: set[str] = set()
        for filename, content in manifests.items():
            try:
                docs = list(yaml.safe_load_all(content))
            except Exception:
                continue
            for doc in docs:
                if not isinstance(doc, dict):
                    continue
                if doc.get("kind") not in {"Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob"}:
                    continue
                name = ((doc.get("metadata") or {}).get("name")) or filename
                spec = (((doc.get("spec") or {}).get("template") or {}).get("spec") or {})

                for c in (spec.get("containers") or []) + (spec.get("initContainers") or []):
                    img = str(c.get("image") or "")
                    if not img:
                        continue
                    repo, _, tag = img.rpartition(":") if ":" in img else (img, "", "")
                    if (
                        img == "placeholder" or img == "8080"
                        or img.startswith("placeholder/") or img.startswith("placeholder:")
                        or repo in {"placeholder", "8080"}
                        or tag in {"placeholder", "8080"}
                    ):
                        bad.add(name)
                        break

                for v in (spec.get("volumes") or []):
                    hp = (v.get("hostPath") or {}).get("path")
                    pvc = (v.get("persistentVolumeClaim") or {}).get("claimName")
                    if hp == "placeholder" or pvc == "placeholder":
                        bad.add(name)
                        break

        return sorted(bad)

    async def _load_existing_k8s_manifests(
        self, vcs: "BaseVCSAdapter",
    ) -> dict[str, str]:
        """Read K8s manifests already present in the repo via the baked
        /opt/helex/scripts/k8s_collect.py script.

        Returns {basename: yaml_content}.

        Replaces the prior `python3 -c "<chunked-hex-write>"` approach.
        ACI's `execute_command` rejects multi-KB command strings AND
        tokenises commands in a way that collapses shlex single-quote
        escapes, so any non-trivial `python3 -c "..."` invocation
        silently failed.  Now uses the proven 3-token shape
        (`python3 /opt/helex/scripts/k8s_collect.py <urlsafe-b64>`)
        with a ||GZ:<gzip+b64>|| framed result — same transport as
        svc_parse / trivy_scan / scip_index.
        """
        loop = asyncio.get_running_loop()

        # URL-safe-b64 argv token.  k8s_collect.py currently ignores the
        # config but the slot is plumbed through for future tuning
        # (e.g. extra candidate dirs, per-file size caps).
        cfg = {}
        cfg_b64 = base64.urlsafe_b64encode(
            json.dumps(cfg).encode()
        ).decode()
        result = await loop.run_in_executor(
            None,
            lambda: vcs.exec(
                ["python3", "/opt/helex/scripts/k8s_collect.py", cfg_b64],
                timeout=180,
            ),
        )
        raw = result.stdout or ""
        logger.info(
            "[code_intelligence] existing_k8s: exec stdout_len=%d "
            "has_frame=%s stderr_sample=%r",
            len(raw), ("||GZ:" in raw),
            (result.stderr or "")[:200],
        )

        # Use the same _decode_framed pattern as source_security_scan.
        # Reuse a slimmed inline decoder so we don't have to move the
        # helper to a shared module right now.
        _ANSI_RE_LOC = re.compile(
            r'\x1b(?:\[[\x20-\x3f]*[\x40-\x7e]|[\x20-\x2f]+[\x40-\x7e]'
            r'|\][^\x07\x1b]*(?:\x07|\x1b\\)|[P\^_X][^\x1b]*\x1b\\|[@-~])'
        )
        cleaned = re.sub(
            r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '',
            _ANSI_RE_LOC.sub("", raw),
        )
        # Decode every ||GZ:|| frame; keep the last valid JSON.
        starts = [m.start() for m in re.finditer(r"\|\|(?:GZ:)?", cleaned)]
        doc: dict | None = None
        for i, s in enumerate(starts):
            seg = cleaned[s:(starts[i + 1] if i + 1 < len(starts) else len(cleaned))]
            is_gz = seg.startswith("||GZ:")
            body = seg[5:] if is_gz else seg[2:]
            body = re.sub(r"[^A-Za-z0-9+/]", "", body)
            if not body:
                continue
            body += "=" * ((4 - len(body) % 4) % 4)
            try:
                dec = base64.b64decode(body)
                if is_gz:
                    dec = gzip.decompress(dec)
                cand = json.loads(dec.decode("utf-8", errors="replace"))
                if isinstance(cand, dict):
                    doc = cand   # last valid wins
            except Exception:
                continue

        if doc is None:
            logger.warning(
                "[code_intelligence] existing_k8s: no decodable frame "
                "(stdout_len=%d) — is the sandbox image rebuilt with "
                "k8s_collect.py at /opt/helex/scripts/?",
                len(raw),
            )
            return {}

        if doc.get("fatal_error"):
            logger.warning(
                "[code_intelligence] existing_k8s: sandbox script crashed:\n%s",
                str(doc["fatal_error"])[:1500],
            )
            return {}

        manifests = doc.get("manifests") or {}
        if not isinstance(manifests, dict):
            return {}
        diag = doc.get("diagnostics") or {}
        logger.info(
            "[code_intelligence] existing_k8s: loaded %d manifest(s) from "
            "dirs %s (candidate_count=%d, truncated=%d)",
            len(manifests),
            diag.get("dirs_scanned", []),
            diag.get("candidate_count", -1),
            diag.get("truncated", 0),
        )
        if diag.get("skipped"):
            logger.info(
                "[code_intelligence] existing_k8s: skipped %d file(s): %s",
                len(diag["skipped"]), diag["skipped"][:5],
            )
        return {k: str(v) for k, v in manifests.items()}

    # NOTE: the legacy in-band chunked-hex script-write helper below is
    # no longer used by _load_existing_k8s_manifests (which now invokes
    # the baked /opt/helex/scripts/k8s_collect.py).  Kept for reference
    # only — once kompose is also moved to a baked script, this block
    # can be deleted entirely.
    async def _legacy_unused_load_k8s_loader_body(self, vcs: "BaseVCSAdapter"):  # pragma: no cover
        loop = asyncio.get_running_loop()
        _ansi_re = re.compile(
            r'\x1b(?:'
            r'\[[\x20-\x3f]*[\x40-\x7e]'
            r'|[\x20-\x2f]+[\x40-\x7e]'
            r'|\][^\x07\x1b]*(?:\x07|\x1b\\)'
            r'|[P\^_X][^\x1b]*\x1b\\'
            r'|[@-~]'
            r')'
        )
        def _clean(raw: str) -> str:
            return re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', _ansi_re.sub("", raw or ""))

        async def _run_py(script: str, *, path: str, timeout: int) -> str:
            # Hex transport, CHUNKED.  ACI's `execute_command` rejects
            # command strings over ~2 KB.  Stream the script in append
            # chunks (~512 raw bytes / ~1100-char command per call).
            # `python3 -c` with single-quoted Python is now reliable; the
            # earlier silent-write failure was because the hex string
            # alone overflowed ACI's command-length cap.
            CHUNK_RAW_BYTES = 512
            _b = script.encode()
            _n_chunks = (len(_b) + CHUNK_RAW_BYTES - 1) // CHUNK_RAW_BYTES
            # Step 1: truncate.  Use a quote-free Python expression.
            _trunc = await loop.run_in_executor(
                None, lambda: vcs.exec(
                    ["python3", "-c", f"open('{path}','wb').write(b'')"],
                    timeout=15,
                ),
            )
            if (_trunc.stdout or "").strip():
                logger.info(
                    "[code_intelligence] _run_py: truncate stdout=%r",
                    (_trunc.stdout or "")[:300],
                )
            # Step 2: append chunks.
            for _i in range(0, len(_b), CHUNK_RAW_BYTES):
                _hex_chunk = _b[_i:_i + CHUNK_RAW_BYTES].hex()
                _wexpr = (
                    f"open('{path}','ab').write(bytes.fromhex('{_hex_chunk}'))"
                )
                _wres = await loop.run_in_executor(
                    None, lambda e=_wexpr: vcs.exec(
                        ["python3", "-c", e], timeout=15,
                    ),
                )
                _wout = (_wres.stdout or "").strip()
                if _wout:
                    logger.info(
                        "[code_intelligence] _run_py: chunk %d/%d write stdout=%r",
                        _i // CHUNK_RAW_BYTES + 1, _n_chunks, _wout[:200],
                    )
            # Step 3: verify the file exists and has the expected size.
            _verify = await loop.run_in_executor(
                None, lambda: vcs.exec(
                    ["ls", "-l", path], timeout=10,
                ),
            )
            logger.info(
                "[code_intelligence] _run_py: post-write ls %s: stdout=%r",
                path, (_verify.stdout or "")[:200],
            )
            # Step 4: execute.
            res = await loop.run_in_executor(
                None, lambda: vcs.exec(["python3", path], timeout=timeout)
            )
            return res.stdout or ""

        run_script = "\n".join([
            "import base64,glob,os,sys",
            # Same expanded list as _detect_iac_flags, including the
            # hyphenated `kubernetes-manifests` / `k8s-manifests` variants
            # microservices-demo uses.
            "dirs=['k8s','kubernetes','manifests','kube','deploy',"
            "'release','kustomize','helm-chart','charts','overlays','base',"
            "'kubernetes-manifests','k8s-manifests','kustomize-manifests']",
            "paths=set()",
            "for d in dirs:",
            " for ext in ('yaml','yml'):",
            "  paths.update(glob.glob('/repo/'+d+'/**/*.'+ext, recursive=True))",
            # Substring match — picks up app-manifests/, infra-k8s/,
            # deploy-kustomize/, etc.
            "try:",
            " for e in os.listdir('/repo'):",
            "  ep=os.path.join('/repo',e)",
            "  if not os.path.isdir(ep):continue",
            "  el=e.lower()",
            "  if 'manifest' in el or 'k8s' in el or 'kubernetes' in el or 'kustomize' in el:",
            "   for ext in ('yaml','yml'):",
            "    paths.update(glob.glob(ep+'/**/*.'+ext, recursive=True))",
            "except: pass",
            # Also pick up loose top-level manifests that look like K8s.
            "for ext in ('yaml','yml'):",
            " for f in glob.glob('/repo/*.'+ext):",
            "  try:",
            "   c=open(f).read(2000)",
            "   if 'apiVersion:' in c and 'kind:' in c: paths.add(f)",
            "  except Exception: pass",
            "w=sys.stdout.write",
            "for f in sorted(paths):",
            " name=os.path.basename(f)",
            " try:",
            # HEX (not std-b64) so ACI's `+`-stripping URL-decoder can't
            # mangle chunks mid-flight.  Alphabet `[0-9a-f]` only; 2× the
            # size of b64 but guaranteed safe over ACI's exec WS.
            "  data=open(f,'rb').read().hex()",
            " except Exception as exc:",
            "  w('!ERR '+name+' '+str(exc)[:120]+'\\n');continue",
            " w('!FIL '+name+' '+str(len(data))+'\\n')",
            " for i in range(0, len(data), 160):",
            "  ck=data[i:i+160]",
            "  w('!CHK '+str(len(ck))+' '+ck+'\\n')",
            "w('!END\\n')",
            "sys.stdout.flush()",
        ])

        def _parse_chunks(raw: str) -> tuple[dict[str, str], set[str]]:
            out: dict[str, str] = {}
            failed: set[str] = set()
            cur_name: str | None = None
            cur_expected: int = 0
            cur_chunks: list[str] = []
            cur_bad: bool = False

            def commit() -> None:
                nonlocal cur_name, cur_expected, cur_chunks, cur_bad
                if cur_name is None:
                    return
                name = cur_name
                if cur_bad:
                    failed.add(name)
                else:
                    joined = "".join(cur_chunks)
                    if len(joined) != cur_expected:
                        logger.warning(
                            "[code_intelligence] existing_k8s: %s length mismatch (got=%d expected=%d)",
                            name, len(joined), cur_expected,
                        )
                        failed.add(name)
                    else:
                        try:
                            # Hex decode (script now emits .hex() chunks).
                            out[name] = bytes.fromhex(joined).decode(
                                "utf-8", errors="replace",
                            )
                        except Exception as exc:
                            logger.warning(
                                "[code_intelligence] existing_k8s: decode failed for %s: %s",
                                name, exc,
                            )
                            failed.add(name)
                cur_name, cur_expected, cur_chunks, cur_bad = None, 0, [], False

            for line in raw.splitlines():
                if line.startswith("!FIL "):
                    commit()
                    parts = line[5:].rsplit(" ", 1)
                    if len(parts) == 2 and parts[1].isdigit():
                        cur_name = parts[0]
                        cur_expected = int(parts[1])
                elif line.startswith("!CHK ") and cur_name is not None and not cur_bad:
                    parts = line[5:].split(" ", 1)
                    if len(parts) != 2 or not parts[0].isdigit():
                        continue
                    expected_len, chunk = int(parts[0]), parts[1]
                    chunk = re.sub(r'[^0-9a-fA-F]', '', chunk)
                    if len(chunk) != expected_len:
                        logger.warning(
                            "[code_intelligence] existing_k8s: %s chunk length mismatch (got=%d expected=%d)",
                            cur_name, len(chunk), expected_len,
                        )
                        cur_bad = True
                        continue
                    cur_chunks.append(chunk)
                elif line.startswith("!END"):
                    commit()
                    break
            commit()
            return out, failed

        try:
            logger.info(
                "[code_intelligence] existing_k8s: invoking loader (script_len=%d)",
                len(run_script),
            )
            stdout = await _run_py(run_script, path="/tmp/k8s_collect.py", timeout=180)
            raw = _clean(stdout)
            # Always log the raw outcome so silent failures are visible.
            _fil_count = raw.count("!FIL ")
            _chk_count = raw.count("!CHK ")
            _err_count = raw.count("!ERR ")
            logger.info(
                "[code_intelligence] existing_k8s: exec result stdout_len=%d "
                "fil=%d chk=%d err=%d has_end=%s head=%r",
                len(stdout or ""), _fil_count, _chk_count, _err_count,
                ("!END" in raw), raw[:200],
            )
            if "!END" not in raw:
                logger.warning(
                    "[code_intelligence] existing_k8s: missing END marker (stdout_len=%d)",
                    len(raw),
                )
                return {}

            manifests, failed = _parse_chunks(raw)
            logger.info(
                "[code_intelligence] existing_k8s: parsed %d manifest(s), %d failed",
                len(manifests), len(failed),
            )

            if failed:
                logger.warning(
                    "[code_intelligence] existing_k8s: retrying %d corrupted file(s): %s",
                    len(failed), sorted(failed),
                )
                retry_script = "\n".join([
                    "import base64,os,sys,json,glob",
                    f"names={json.dumps(sorted(failed))}",
                    # Re-glob the same dirs so we can find each name's full path.
                    "dirs=['k8s','kubernetes','manifests','kube','deploy']",
                    "paths={}",
                    "for d in dirs:",
                    " for ext in ('yaml','yml'):",
                    "  for p in glob.glob('/repo/'+d+'/**/*.'+ext, recursive=True):",
                    "   paths.setdefault(os.path.basename(p), p)",
                    "for ext in ('yaml','yml'):",
                    " for p in glob.glob('/repo/*.'+ext):",
                    "  paths.setdefault(os.path.basename(p), p)",
                    "w=sys.stdout.write",
                    "for name in names:",
                    " p=paths.get(name)",
                    " if not p: w('!ERR '+name+' not_found\\n');continue",
                    " try:",
                    "  data=base64.b64encode(open(p,'rb').read()).decode()",
                    " except Exception as exc:",
                    "  w('!ERR '+name+' '+str(exc)[:120]+'\\n');continue",
                    " w('!FIL '+name+' '+str(len(data))+'\\n')",
                    " for i in range(0, len(data), 160):",
                    "  ck=data[i:i+160]",
                    "  w('!CHK '+str(len(ck))+' '+ck+'\\n')",
                    "w('!END\\n')",
                    "sys.stdout.flush()",
                ])
                try:
                    retry_stdout = await _run_py(
                        retry_script, path="/tmp/k8s_retry.py", timeout=120
                    )
                    retry_raw = _clean(retry_stdout)
                    if "!END" in retry_raw:
                        recovered, still_failed = _parse_chunks(retry_raw)
                        manifests.update(recovered)
                        if still_failed:
                            logger.warning(
                                "[code_intelligence] existing_k8s: still corrupted after retry: %s",
                                sorted(still_failed),
                            )
                except Exception as exc:
                    logger.warning("[code_intelligence] existing_k8s retry failed: %s", exc)

            logger.info(
                "[code_intelligence] existing_k8s: %d manifest files loaded", len(manifests),
            )
            return manifests

        except Exception as exc:
            logger.warning("[code_intelligence] existing_k8s read failed: %s", exc)
            return {}

    def _assemble_report(
        self,
        prefetched_meta: dict[str, Any],
        tool_artifacts: dict[str, Any],
        parsed_service_data: "dict[str, dict] | None",
        cicd_data: "dict[str, Any] | None",
        iac_flags: "dict[str, bool] | None",
        ast_facts: "dict[str, Any] | None" = None,
        scip_facts: "dict[str, Any] | None" = None,
        config_facts: "dict[str, Any] | None" = None,
        edge_facts: "dict[str, Any] | None" = None,
        route_facts: "dict[str, Any] | None" = None,
        storage_facts: "dict[str, Any] | None" = None,
        cloud_sdk_grep_lines: "list[str] | None" = None,
        iac_bundle: "Any | None" = None,    # iac_intelligence.IacIntelligenceBundle
        frontend_configs: "dict[str, tuple[str, str]] | None" = None,
        workload_grep_lines: "list[str] | None" = None,
        workload_configs: "dict[str, dict[str, str]] | None" = None,
        runtime_signals_grep_lines: "list[str] | None" = None,
        observability_grep_lines: "list[str] | None" = None,
        integrations_grep_lines: "list[str] | None" = None,
        workflow_grep_lines: "list[str] | None" = None,
        data_platform_grep_lines: "list[str] | None" = None,
        domain_grep_lines: "list[str] | None" = None,
        compliance_grep_lines: "list[str] | None" = None,
        grpc_client_grep_lines: "list[str] | None" = None,
        data_platform_file_presence: "dict[str, bool] | None" = None,
    ) -> ArchitectureReport:
        """Build ArchitectureReport deterministically from pre-computed inputs."""
        from backend.shared.schemas.pipeline_state import (
            ServiceInfo, ServiceEdge, ExternalService, ExternalServiceType,
            ServiceWorkloadProfile, WorkloadType, ServiceKind,
            StorageSpec, ConfigSpec, IngressRoute, NodeAffinitySpec, SecuritySpec,
            RouteInfo,
        )

        svc_paths: dict[str, str] = tool_artifacts.get("service_paths") or {}

        # ── 1. Services ────────────────────────────────────────────────────────
        new_services: list[ServiceInfo] = []
        covered: set[str] = set()
        # name → discovered directory path (authoritative for WHERE the
        # code lives — incl. "." for a repo-root service).  Used so a
        # parsed service whose path the compose map doesn't carry falls
        # back to its real directory, not its NAME (which made a
        # root-located backend get path="proshop" instead of ".").
        _disc_paths: dict[str, str] = {}
        for _c in (tool_artifacts.get("discovered_services") or []):
            if isinstance(_c, dict) and _c.get("name"):
                _disc_paths[str(_c["name"])] = str(_c.get("path") or "").strip()
        for svc_name, det in (parsed_service_data or {}).items():
            new_services.append(ServiceInfo(
                name=svc_name,
                path=(det.get("path")
                      or svc_paths.get(svc_name)
                      or _disc_paths.get(svc_name)
                      or svc_name),
                language=det.get("language", ""),
                framework=det.get("framework", ""),
                entry_point=det.get("entry_point", ""),
                start_command=det.get("start_command", ""),
                build_command=det.get("build_command", ""),
                build_output_dir=det.get("build_output_dir", ""),
                exposed_ports=det.get("exposed_ports", []),
                dependencies=det.get("dependencies", {}),
            ))
            covered.add(svc_name.lower())

        for n in (tool_artifacts.get("service_names") or []):
            if str(n).lower() in covered:
                continue
            new_services.append(ServiceInfo(
                name=str(n), path=svc_paths.get(str(n), str(n)),
                language="", framework="", entry_point="", start_command="",
                build_command="", build_output_dir="", exposed_ports=[], dependencies={},
            ))
            covered.add(str(n).lower())

        # discover_services fallback: candidates not present in compose / parsed
        # data.  Dedup by both name and path so a renamed-by-compose service is
        # not duplicated.
        covered_paths = {s.path.lower() for s in new_services if s.path}
        discovered = tool_artifacts.get("discovered_services") or []
        for cand in discovered:
            if not isinstance(cand, dict):
                continue
            name = str(cand.get("name") or "").strip()
            path = str(cand.get("path") or "").strip() or name
            if not name:
                continue
            if name.lower() in covered or path.lower() in covered_paths:
                continue
            new_services.append(ServiceInfo(
                name=name, path=path,
                language=cand.get("language_hint", ""),
                framework="", entry_point="", start_command="",
                build_command="", build_output_dir="",
                exposed_ports=[], dependencies={},
            ))
            covered.add(name.lower())
            covered_paths.add(path.lower())

        # ── 1b. Keep only DEPLOYABLE units (deployment evidence) ──────────────
        # No name blocklists.  A directory is a service only with positive,
        # deterministic deployment evidence:
        #
        #   * AUTHORITATIVE MODE — the repo ships its own orchestration
        #     (docker-compose `services:` / k8s workloads).  That roster IS
        #     the service list, period: a discovered/parsed dir is kept iff
        #     it is declared there.  `src/`, `genproto/`, `tracetesting/`
        #     are not compose services → dropped; every real service AND
        #     every infra container (prometheus, kafka, …) IS a compose
        #     service → kept.  No naming involved.
        #   * BOOTSTRAP MODE — no orchestration at all (IaC-from-scratch).
        #     Keep a dir iff it has its own Dockerfile, a runnable build
        #     manifest (deps / entry / start / build cmd), or a detected
        #     server bind.  Real services have these; library/tooling dirs
        #     do not.
        #
        # A path that is a strict parent of ≥2 other service paths is a
        # container directory (`src/`), never a unit — dropped structurally
        # in either mode.
        _roster: set[str] = {
            str(n).strip().lower()
            for n in (tool_artifacts.get("service_names") or [])
            if str(n).strip()
        }
        for _kn in (tool_artifacts.get("k8s_service_names")
                    or tool_artifacts.get("kubernetes_workloads") or []):
            if str(_kn).strip():
                _roster.add(str(_kn).strip().lower())
        _has_orch = bool(_roster)

        _df_map = tool_artifacts.get("dockerfile_map") or {}
        _disc_df = {
            str(c.get("name") or c.get("path") or "").lower()
            for c in (tool_artifacts.get("discovered_services") or [])
            if isinstance(c, dict) and c.get("has_dockerfile")
        }
        _parsed_df = {
            str(k).lower()
            for k, v in (parsed_service_data or {}).items()
            if isinstance(v, dict) and v.get("dockerfile")
        }
        _paths_norm = [(o.path or "").strip("/").lower() for o in new_services]

        def _own_dockerfile(s: ServiceInfo) -> bool:
            nm, pth = s.name.lower(), (s.path or "").lower()
            if nm in _disc_df or pth in _disc_df or nm in _parsed_df:
                return True
            for _k in _df_map:
                kl = str(_k).lower()
                if kl in (nm, pth) or kl.endswith("/" + nm) \
                        or (pth and kl.startswith(pth + "/")):
                    return True
            return False

        def _runnable(s: ServiceInfo) -> bool:
            return bool(s.dependencies or s.entry_point
                        or s.start_command or s.build_command)

        def _parent_collision(s: ServiceInfo) -> bool:
            p = (s.path or "").strip("/").lower()
            if not p:
                return False
            return sum(1 for q in _paths_norm
                       if q != p and q.startswith(p + "/")) >= 2

        _kept: list[ServiceInfo] = []
        for s in new_services:
            nm = s.name.lower()
            bn = (s.path or s.name).rstrip("/").rsplit("/", 1)[-1].lower()
            if _parent_collision(s):
                logger.info("[code_intelligence] dropped container dir: "
                            "%s (%s) — parent of ≥2 services", s.name, s.path)
                continue
            if _has_orch:
                keep = (nm in _roster) or (bn in _roster)
            else:
                keep = (_own_dockerfile(s) or _runnable(s)
                        or bool(s.exposed_ports))
            if keep:
                _kept.append(s)
            else:
                logger.info(
                    "[code_intelligence] dropped non-deployable dir: %s (%s) "
                    "— %s", s.name, s.path,
                    "not in compose/k8s roster" if _has_orch
                    else "no Dockerfile/manifest/port",
                )
        if _kept:
            new_services = _kept
        else:
            # The filter would drop EVERY service — usually because the
            # runnable signals (build/start commands, ports) haven't been
            # backfilled yet at this stage.  Rather than blindly keeping
            # everyone (which re-admits IaC-definition directories), drop
            # the known app-level IaC dirs that are CONSUMED by the
            # Module B readers and never containerized — chiefly the
            # Amplify Gen 2 `amplify/` backend (defineBackend / aws-cdk-lib).
            # Keep the rest so we never emit zero services.
            _iac_def_dir_names = {"amplify"}
            _non_iac = [
                s for s in new_services
                if (s.path or s.name).rstrip("/").rsplit("/", 1)[-1].lower()
                not in _iac_def_dir_names
            ]
            if _non_iac and len(_non_iac) < len(new_services):
                for s in new_services:
                    if s not in _non_iac:
                        logger.info(
                            "[code_intelligence] dropped IaC-definition dir: "
                            "%s (%s) — Amplify/CDK backend, consumed by IaC "
                            "readers, not a container", s.name, s.path,
                        )
                new_services = _non_iac

        # ── 1c. Job-vs-Service classifier (evidential) ────────────────────────
        # A compose roster includes one-shot containers (migrations, seed,
        # docs/test generators) that are NOT long-running services and
        # must not get a Deployment/Service/Ingress.  Classify ONLY by the
        # repo's OWN explicit lifecycle declaration — never by parsing
        # command/name strings (that brittleness is exactly what the
        # service filter abandoned):
        #
        #   AUTHOR-DECLARED one-shot  → Job, drop:
        #     * compose `restart: "no"` / "none"  (Docker's canonical
        #       "this container is not meant to stay up"), OR
        #     * an unambiguous one-shot image (flyway / liquibase /
        #       migrate / dbmate — these images ONLY run a finite task).
        #   SERVER evidence overrides (still a Service, keep):
        #     * publishes ports, OR something `depends_on` it, OR it
        #       `depends_on` a broker/datastore (a worker/consumer is
        #       long-running even with no ports & restart:no).
        #
        # No explicit declaration → NOT dropped.  Unset `restart` is the
        # Docker default and not positive evidence, so real services that
        # simply omit it are never misclassified.  We assert only what
        # the repo states.
        _compose_svcs = (tool_artifacts.get("services") or {})
        if isinstance(_compose_svcs, dict) and _compose_svcs:
            _dep_in: set[str] = set()
            for _de in (tool_artifacts.get("depends_on_edges") or []):
                if isinstance(_de, dict) and _de.get("service_to"):
                    _dep_in.add(str(_de["service_to"]).lower())
            # ONLY message brokers protect a no-port/restart:no service
            # as a long-running consumer.  A datastore dep (postgres,
            # redis, …) is NEUTRAL — migration/seed jobs depend on DBs
            # too, so it must not shield a one-shot from classification.
            _BROKER_DEP = ("kafka", "rabbit", "amqp", "nats", "pulsar",
                           "queue", "broker", "eventhub", "servicebus",
                           "pubsub", "sqs")
            _ONESHOT_IMG = re.compile(
                r"(^|/)(flyway|liquibase|amacneil/dbmate|dbmate)|"
                r"migrate/migrate", re.I)
            _ONESHOT_RESTART = {"no", "none", '"no"', "'no'", "false"}

            def _is_job(s: ServiceInfo) -> bool:
                cfg = (_compose_svcs.get(s.name) or {}).get("config") or {}
                if not cfg:
                    return False
                _restart = str(cfg.get("restart") or "").strip().lower()
                _img = str(cfg.get("image") or "")
                _declared_oneshot = (
                    _restart in _ONESHOT_RESTART
                    or bool(_ONESHOT_IMG.search(_img))
                )
                if not _declared_oneshot:
                    return False        # no explicit signal → keep
                # SERVER evidence overrides the one-shot declaration.
                if cfg.get("ports"):
                    return False
                if s.name.lower() in _dep_in:
                    return False
                _deps = [str(d).lower() for d in (cfg.get("depends_on") or [])]
                if any(any(b in d for b in _BROKER_DEP) for d in _deps):
                    return False
                return True

            _svc_only = [s for s in new_services if not _is_job(s)]
            for s in new_services:
                if s not in _svc_only:
                    logger.info(
                        "[code_intelligence] classified one-shot Job "
                        "(restart:no / job-image), dropped: %s (%s)",
                        s.name, s.path,
                    )
            if _svc_only:
                new_services = _svc_only

        # ── 2. Architecture type ───────────────────────────────────────────────
        # Classified later (just before report assembly) once edges,
        # messaging, and external services are resolved — those are the
        # real evidence, not a bare service count.
        arch_type = ArchitectureType.UNKNOWN

        # ── 3. has_compose / has_dockerfile / build_tool ──────────────────────
        dockerfile_map = tool_artifacts.get("dockerfile_map") or {}
        has_compose    = bool(tool_artifacts.get("service_names"))
        discovered_dockerfile = any(
            isinstance(c, dict) and c.get("has_dockerfile")
            for c in discovered
        )
        has_dockerfile = bool(dockerfile_map) or has_compose or discovered_dockerfile
        compose_path   = "docker-compose.yml" if has_compose else ""
        build_tool     = "docker" if has_dockerfile else ""

        # ── 4. Service edges ───────────────────────────────────────────────────
        structural_edge_map: dict[tuple[str, str], dict] = {}
        for e in (tool_artifacts.get("services_edges") or []):
            if isinstance(e, dict):
                key = (e.get("service_from", ""), e.get("service_to", ""))
                structural_edge_map[key] = e

        raw_edges = list(structural_edge_map.values()) or (tool_artifacts.get("depends_on_edges") or [])
        edges: list[ServiceEdge] = []
        for e in raw_edges:
            if not isinstance(e, dict):
                continue
            try:
                proto    = e.get("protocol", "http")
                proto_lc = proto.lower()
                avg_ms   = float(e.get("avg_latency_ms") or (
                    5.0   if ("grpc"  in proto_lc or "rpc"   in proto_lc) else
                    2.0   if ("redis" in proto_lc or "cache" in proto_lc) else
                    100.0 if ("kafka" in proto_lc or "queue" in proto_lc or "amqp" in proto_lc) else
                    50.0
                ))
                edges.append(ServiceEdge(
                    service_from=e.get("service_from", ""),
                    service_to=e.get("service_to", ""),
                    protocol=proto,
                    frequency_per_sec=float(e.get("frequency_per_sec") or 1.0),
                    data_size_kb=float(e.get("data_size_kb") or 5.0),
                    is_critical=bool(e.get("is_critical", False)),
                    communication_pattern=e.get("communication_pattern", "sync_http"),
                    avg_latency_ms=avg_ms,
                    p99_latency_ms=float(e.get("p99_latency_ms") or avg_ms * 4),
                    request_size_kb=float(e.get("request_size_kb") or 2.0),
                    response_size_kb=float(e.get("response_size_kb") or 3.0),
                ))
            except Exception:
                pass

        _known_names = {s.name.lower() for s in new_services}
        fixed_edges: list[ServiceEdge] = []
        for edge in edges:
            if edge.avg_latency_ms == 0.0 and edge.p99_latency_ms == 0.0:
                proto_lc = (edge.protocol or "").lower()
                avg = (
                    5.0   if ("grpc"  in proto_lc or "rpc"   in proto_lc) else
                    2.0   if ("redis" in proto_lc or "cache" in proto_lc) else
                    100.0 if ("kafka" in proto_lc or "queue" in proto_lc) else
                    50.0
                )
                edge = edge.model_copy(update={"avg_latency_ms": avg, "p99_latency_ms": avg * 4})
            if (edge.service_from.lower() in _known_names
                    and edge.service_to.lower() in _known_names
                    and edge.service_from.lower() != edge.service_to.lower()):
                fixed_edges.append(edge)

        # ── Env-var wiring → service edges ────────────────────────────────
        # Microservices that discover peers via `<TARGET>_SERVICE_ADDR` /
        # `_URL` / `_HOST` / `_ENDPOINT` env vars (the Hipster Shop pattern)
        # produce zero structural edges from compose/k8s "depends_on" alone
        # — the wiring is in the deployment manifests' env spec, not the
        # graph schema.  Walk every service's env map, extract the target
        # prefix, and emit an edge when the prefix lowercases to a known
        # service.
        #
        # Pulls env from two sources:
        #   * tool_artifacts["services"][name]["config"]["environment"]
        #     (populated by compose + kompose-converted k8s manifests)
        #   * each service's Dockerfile-derived env (covers ENV lines that
        #     name peers directly without K8s wiring)
        try:
            _ENV_TO_TARGET = re.compile(
                r"^([A-Z][A-Z0-9_]*?)_(?:SERVICE_)?"
                r"(?:ADDR|ADDRESS|URL|HOST|ENDPOINT|URI|TARGET)$"
            )
            _per_svc_env: dict[str, dict[str, str]] = {}
            _ts_svcs = tool_artifacts.get("services") or {}
            if isinstance(_ts_svcs, dict):
                for _sn, _sp in _ts_svcs.items():
                    if not isinstance(_sp, dict):
                        continue
                    _se = (_sp.get("config") or {}).get("environment") or {}
                    if isinstance(_se, dict):
                        _per_svc_env.setdefault(_sn, {}).update(
                            {str(k): str(v) for k, v in _se.items()}
                        )
                    elif isinstance(_se, list):
                        for _entry in _se:
                            _es = str(_entry)
                            if "=" not in _es:
                                continue
                            _k, _v = _es.split("=", 1)
                            _per_svc_env.setdefault(_sn, {})[_k.strip()] = _v.strip()
            for _svc in new_services:
                _df_env = (
                    getattr(getattr(_svc, "dockerfile_facts", None), "env", None)
                    or {}
                )
                if _df_env:
                    _per_svc_env.setdefault(_svc.name, {}).update(_df_env)

            _existing_edge_keys = {
                (e.service_from.lower(), e.service_to.lower())
                for e in fixed_edges
            }
            _env_wired = 0
            for _src_svc, _envmap in _per_svc_env.items():
                _src_lc = _src_svc.lower()
                for _key, _val in _envmap.items():
                    _m = _ENV_TO_TARGET.match(_key)
                    if not _m:
                        continue
                    _prefix = _m.group(1).lower()
                    # Find a service whose lowercased name matches the
                    # prefix.  Resolution order (each rule is tried in
                    # turn; first hit wins):
                    #   1) Exact name match.
                    #   2) Service whose name STARTS with the flat
                    #      prefix.  Critical for short prefixes — `AD`
                    #      → `adservice` (NOT `loadgenerator` which
                    #      also contains `ad` mid-string).
                    #   3) Service whose name ENDS with the flat
                    #      prefix.  Less common but covers cases like
                    #      `*_SHIPPING_ADDR` if the service is named
                    #      `int-shipping`.
                    #   4) Last resort: longest containing-substring
                    #      match.  Keeps prior recall for
                    #      `PRODUCT_CATALOG` → `productcatalogservice`.
                    # Prior bug: rule 4 was rule 2 with no startswith
                    # check, so `AD` → `loadgenerator` (wrong, longer)
                    # instead of `adservice`.
                    _flat = _prefix.replace("_", "")
                    _target = None
                    if _flat:
                        _target = next(
                            (n for n in _known_names if n == _flat),
                            None,
                        )
                        if not _target:
                            _target = next(
                                (n for n in sorted(_known_names, key=len)
                                 if n.startswith(_flat)),
                                None,
                            )
                        if not _target:
                            _target = next(
                                (n for n in sorted(_known_names, key=len)
                                 if n.endswith(_flat)),
                                None,
                            )
                        if not _target:
                            _target = next(
                                (n for n in sorted(_known_names, key=len, reverse=True)
                                 if _flat in n),
                                None,
                            )
                    if not _target or _target == _src_lc:
                        continue
                    _key_pair = (_src_lc, _target)
                    if _key_pair in _existing_edge_keys:
                        continue
                    _existing_edge_keys.add(_key_pair)
                    fixed_edges.append(ServiceEdge(
                        service_from=_src_svc,
                        service_to=next(
                            (s.name for s in new_services
                             if s.name.lower() == _target),
                            _target,
                        ),
                        protocol="grpc",  # microservices-demo style; safe default
                        frequency_per_sec=1.0,
                        data_size_kb=5.0,
                        is_critical=False,
                        communication_pattern="sync_grpc",
                        avg_latency_ms=5.0,
                        p99_latency_ms=20.0,
                        request_size_kb=2.0,
                        response_size_kb=3.0,
                    ))
                    _env_wired += 1
            logger.info(
                "[code_intelligence] env-var wiring: scanned %d service env "
                "map(s), derived %d edge(s) from *_SERVICE_ADDR / _URL / _HOST "
                "/ _ENDPOINT patterns",
                len(_per_svc_env), _env_wired,
            )
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] env-var wiring edge detection failed: %r",
                _exc,
            )

        # ── gRPC client AST → service edges ────────────────────────────────
        # `grpc_client_grep_lines` carries hits for generated-client
        # constructors across Go / Python / Java.  Each hit identifies the
        # TARGET service whose proto-generated stub is being instantiated:
        #
        #   * Go    — `NewProductCatalogServiceClient(conn)`
        #             → target = productcatalogservice
        #   * Python— `demo_pb2_grpc.ProductCatalogServiceStub(channel)`
        #             → target = productcatalogservice
        #   * Java  — `ProductCatalogServiceGrpc.newBlockingStub(channel)`
        #             → target = productcatalogservice
        #
        # The SOURCE service comes from the file path (longest-prefix-match
        # against each `new_services[i].path`).  This is the fallback when
        # neither structural compose `depends_on` nor `*_SERVICE_ADDR` env
        # vars are present (microservices-demo before the K8s manifests
        # land via release/kustomize fix).
        try:
            # Compiled per-language extractor.  `_TARGET_RE` captures the
            # bare TypeName (without `New`, without `Service`, without
            # `Client/Stub/Grpc`) so we can fuzzy-match against existing
            # service names.
            _TARGET_RE = re.compile(
                # Go: `NewXClient` / `NewXServiceClient`
                r"\bNew([A-Z][A-Za-z0-9]+?)(?:Service)?Client\b"
                r"|"
                # Python: `XServiceStub(`
                r"\b([A-Z][A-Za-z0-9]+?)ServiceStub\s*\("
                r"|"
                # Java: `XServiceGrpc`
                r"\b([A-Z][A-Za-z0-9]+?)ServiceGrpc\b"
            )
            # Longest-prefix-match index: { service_path_with_trailing_slash → service_name }
            _path_idx: list[tuple[str, str]] = []
            for _s in new_services:
                _sp = (_s.path or "").replace("\\", "/").strip("/")
                if _sp and _sp != ".":
                    _path_idx.append((_sp + "/", _s.name))
            _path_idx.sort(key=lambda t: len(t[0]), reverse=True)
            _name_lookup = {s.name.lower(): s.name for s in new_services}
            _grpc_wired = 0
            for _line in (grpc_client_grep_lines or []):
                # Grep format: `<filepath>:<lineno>:<content>`.  We split
                # on `:` with maxsplit=2 to keep colons inside the
                # content (e.g. Go's `pb.NewXClient(conn)`).
                _parts = _line.split(":", 2)
                if len(_parts) < 3:
                    continue
                _fp, _, _content = _parts
                _fp_norm = _fp.replace("\\", "/").lstrip("/")
                # Map file → owning service via longest-prefix match.
                _src = next(
                    (name for prefix, name in _path_idx
                     if _fp_norm.startswith(prefix)),
                    None,
                )
                if not _src:
                    continue
                _src_lc = _src.lower()
                for _m in _TARGET_RE.finditer(_content):
                    _t = (_m.group(1) or _m.group(2) or _m.group(3) or "").lower()
                    if not _t:
                        continue
                    # `productcatalog` → service named `productcatalogservice`.
                    # Try exact first, then suffix-with-service, then
                    # contained-as-substring (longest first).
                    _target = (
                        _name_lookup.get(_t)
                        or _name_lookup.get(_t + "service")
                        or next(
                            (orig for lc, orig in sorted(
                                _name_lookup.items(),
                                key=lambda kv: len(kv[0]),
                                reverse=True,
                            ) if _t in lc),
                            None,
                        )
                    )
                    if not _target or _target.lower() == _src_lc:
                        continue
                    _key_pair = (_src_lc, _target.lower())
                    if _key_pair in _existing_edge_keys:
                        continue
                    _existing_edge_keys.add(_key_pair)
                    fixed_edges.append(ServiceEdge(
                        service_from=_src,
                        service_to=_target,
                        protocol="grpc",
                        frequency_per_sec=1.0,
                        data_size_kb=5.0,
                        is_critical=False,
                        communication_pattern="sync_grpc",
                        avg_latency_ms=5.0,
                        p99_latency_ms=20.0,
                        request_size_kb=2.0,
                        response_size_kb=3.0,
                    ))
                    _grpc_wired += 1
            logger.info(
                "[code_intelligence] gRPC client edges: scanned %d grep "
                "line(s), derived %d edge(s) from NewXServiceClient / "
                "XServiceStub / XServiceGrpc patterns",
                len(grpc_client_grep_lines or []), _grpc_wired,
            )
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] gRPC client edge detection failed: %r",
                _exc,
            )

        # ── SCIP-derived cross-service edges (Shape A) ─────────────────────
        # Higher fidelity than the grep above because SCIP RESOLVES symbols
        # rather than text-matching call sites.  Catches services that
        # import a typed stub without ever making a literal `Dial(...)` or
        # `New<X>Client(...)` call (helper methods on the stub class, etc.)
        # — exactly the gap that produced microservices-demo's `unresolved=9`
        # contentless semgrep findings.
        #
        # Each `svc.code_analysis.rpc_client_symbols` is the set of
        # generated-RPC-client class names that service references —
        # `ProductCatalogServiceStub`, `CartServiceClient`,
        # `RecommendationServiceGrpc`, etc.  Stripping the type suffix
        # reveals the target service prefix.
        try:
            _SUFFIX_RE = re.compile(
                r"(?:Service)?(?:Stub|Client|Grpc|TwirpClient|ConnectClient|ServiceProxy)$"
            )
            _name_lookup_scip = {s.name.lower(): s.name for s in new_services}
            # Read directly from scip_facts (rather than waiting for the
            # code_analysis assignment in section 9c) so this resolver runs
            # in section-4 order alongside the other edge detectors.  Build
            # a {service_name: [class_names]} index from the raw SCIP output.
            _scip_services_raw = (scip_facts or {}).get("services") or {}
            _scip_symbols_per_svc: dict[str, list[str]] = {}
            for _scip_path, _facts in _scip_services_raw.items():
                if not isinstance(_facts, dict):
                    continue
                _refs = _facts.get("rpc_client_refs") or {}
                if not isinstance(_refs, dict) or not _refs:
                    continue
                # Map scip_path → service name (longest-prefix-match
                # against new_services[*].path; "." path becomes the
                # fallback for single-service repos).
                _norm = _scip_path.replace("\\", "/").strip("/")
                _owner = None
                for _s in sorted(new_services, key=lambda s: len(s.path or ""), reverse=True):
                    _sp = (_s.path or "").replace("\\", "/").strip("/")
                    if _sp and _sp == _norm:
                        _owner = _s.name
                        break
                if not _owner and _norm == "" and new_services:
                    _owner = new_services[0].name
                if _owner:
                    _scip_symbols_per_svc[_owner] = sorted(_refs.keys())
            _scip_wired = 0
            _scip_scanned = 0
            for _svc in new_services:
                _symbols = _scip_symbols_per_svc.get(_svc.name) or []
                _scip_scanned += len(_symbols)
                _src_lc = _svc.name.lower()
                for _sym in _symbols:
                    # Strip suffix → bare prefix.  E.g.:
                    #   ProductCatalogServiceStub → ProductCatalog
                    #   CartServiceClient         → Cart
                    #   PaymentClient             → Payment
                    _prefix = _SUFFIX_RE.sub("", _sym).lower()
                    if not _prefix:
                        continue
                    # Fuzzy match: exact, then `+service` suffix, then
                    # substring-contained (longest-name first to break ties
                    # toward more specific matches).
                    _target = (
                        _name_lookup_scip.get(_prefix)
                        or _name_lookup_scip.get(_prefix + "service")
                        or next(
                            (orig for lc, orig in sorted(
                                _name_lookup_scip.items(),
                                key=lambda kv: len(kv[0]),
                                reverse=True,
                            ) if _prefix in lc),
                            None,
                        )
                    )
                    if not _target or _target.lower() == _src_lc:
                        continue
                    _key_pair = (_src_lc, _target.lower())
                    if _key_pair in _existing_edge_keys:
                        continue
                    _existing_edge_keys.add(_key_pair)
                    fixed_edges.append(ServiceEdge(
                        service_from=_svc.name,
                        service_to=_target,
                        protocol="grpc",
                        frequency_per_sec=1.0,
                        data_size_kb=5.0,
                        is_critical=True,   # SCIP-resolved = high-confidence backbone call
                        communication_pattern="sync_grpc",
                        avg_latency_ms=5.0,
                        p99_latency_ms=20.0,
                        request_size_kb=2.0,
                        response_size_kb=3.0,
                    ))
                    _scip_wired += 1
            logger.info(
                "[code_intelligence] SCIP rpc edges: scanned %d symbol(s) "
                "across %d service(s), derived %d edge(s)",
                _scip_scanned, len(new_services), _scip_wired,
            )
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] SCIP rpc edge detection failed: %r",
                _exc,
            )

        # ── SCIP-derived package-ownership edges (Shape B + D) ────────────
        # Where Shape A keys off the TYPE-NAME suffix (`...Stub` / `...Grpc`),
        # Shape B/D keys off the PACKAGE.  When emailservice imports any
        # class from `checkoutservice/protos`, and `checkoutservice` is
        # the `own_package` of the checkoutservice repo, that's an edge
        # from emailservice → checkoutservice — no naming convention
        # required.  This catches:
        #   * Shape B: monorepo shared-types (`from users.models import User`
        #     where users/ lives in src/userservice/).
        #   * Shape D: cross-service SDK imports (emailservice depends on
        #     `cartservice-client`, which is the own_package of cartservice).
        #
        # Filtering: skip third-party packages that aren't anyone's
        # own_package (most external_packages); only emit when the
        # package matches some service's own_package exactly OR with a
        # path/dot suffix.  False-positive risk: two services with the
        # same own_package (unlikely in practice — own_package is the
        # service's root module/group ID).
        try:
            # Build {own_package_lower: service_name} from raw scip_facts
            # so we don't depend on code_analysis being committed yet.
            _pkg_owners: dict[str, str] = {}
            _scip_services_raw_bd = (scip_facts or {}).get("services") or {}
            _path_to_name_bd: dict[str, str] = {}
            for _s in new_services:
                _sp = (_s.path or "").replace("\\", "/").strip("/")
                if _sp:
                    _path_to_name_bd[_sp] = _s.name
                elif new_services:
                    _path_to_name_bd[""] = _s.name
            for _scip_path, _facts_b in _scip_services_raw_bd.items():
                if not isinstance(_facts_b, dict):
                    continue
                _norm = _scip_path.replace("\\", "/").strip("/")
                _owner = _path_to_name_bd.get(_norm)
                if not _owner and _norm == "" and new_services:
                    _owner = new_services[0].name
                _own_pkg = (_facts_b.get("own_package") or "").strip()
                if _owner and _own_pkg:
                    _pkg_owners[_own_pkg.lower()] = _owner

            def _resolve_pkg_to_service(pkg: str) -> str | None:
                """Match a referenced package against any service's own_package.

                Tries exact match first; falls back to prefix match with
                `/`/`.` separator so `users/models` resolves to the
                service whose own_package is `users`.
                """
                p = pkg.lower()
                if p in _pkg_owners:
                    return _pkg_owners[p]
                for _own, _name in _pkg_owners.items():
                    if p.startswith(_own + "/") or p.startswith(_own + "."):
                        return _name
                return None

            _bd_wired = 0
            _bd_scanned_pkgs = 0
            for _scip_path, _facts_b in _scip_services_raw_bd.items():
                if not isinstance(_facts_b, dict):
                    continue
                _foreign = _facts_b.get("foreign_class_refs") or {}
                if not isinstance(_foreign, dict) or not _foreign:
                    continue
                _norm = _scip_path.replace("\\", "/").strip("/")
                _src = _path_to_name_bd.get(_norm)
                if not _src and _norm == "" and new_services:
                    _src = new_services[0].name
                if not _src:
                    continue
                _src_lc = _src.lower()
                for _pkg, _classes in _foreign.items():
                    _bd_scanned_pkgs += 1
                    _target = _resolve_pkg_to_service(str(_pkg))
                    if not _target or _target.lower() == _src_lc:
                        continue
                    _key_pair = (_src_lc, _target.lower())
                    if _key_pair in _existing_edge_keys:
                        continue
                    _existing_edge_keys.add(_key_pair)
                    fixed_edges.append(ServiceEdge(
                        service_from=_src,
                        service_to=_target,
                        # `internal` rather than `grpc`/`http` — a shared-
                        # package import is a *coupling* signal, not
                        # necessarily a runtime call.  Architecture proposer
                        # may still route to gRPC at IaC time, but the
                        # detected edge is at compile/build time.
                        protocol="internal",
                        frequency_per_sec=1.0,
                        data_size_kb=1.0,
                        is_critical=True,
                        communication_pattern="sync_internal",
                        avg_latency_ms=1.0,
                        p99_latency_ms=4.0,
                        request_size_kb=1.0,
                        response_size_kb=1.0,
                    ))
                    _bd_wired += 1
            logger.info(
                "[code_intelligence] SCIP package edges (Shape B/D): "
                "scanned %d package ref(s) across %d service(s) "
                "(owners=%d), derived %d edge(s)",
                _bd_scanned_pkgs, len(new_services),
                len(_pkg_owners), _bd_wired,
            )
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] SCIP package edge detection failed: %r",
                _exc,
            )

        # ── 5. External services ───────────────────────────────────────────────
        _EXT_TYPE_MAP: dict[str, ExternalServiceType] = {
            "queue":      ExternalServiceType.QUEUE,
            "cache":      ExternalServiceType.CACHE,
            "database":   ExternalServiceType.DATABASE,
            "monitoring": ExternalServiceType.MONITORING,
            "tracing":    ExternalServiceType.TRACING,
            "storage":    ExternalServiceType.STORAGE,
            "search":     ExternalServiceType.SEARCH,
        }
        ext_svcs: list[ExternalService] = []
        existing_ext: set[str] = set()
        for item in (tool_artifacts.get("external_services") or []):
            if not isinstance(item, dict):
                continue
            name = item.get("name", "")
            if not name or name.lower() in existing_ext:
                continue
            svc_type = _EXT_TYPE_MAP.get((item.get("type") or "").lower(), ExternalServiceType.MONITORING)
            ext_svcs.append(ExternalService(type=svc_type, name=name, version=item.get("version", "")))
            existing_ext.add(name.lower())

        _NAME_EXT_RULES: list[tuple] = [
            (ExternalServiceType.DATABASE,   ("-db", "_db", "database", "postgres", "mysql", "mongo")),
            (ExternalServiceType.CACHE,      ("redis", "valkey", "memcache", "cache")),
            (ExternalServiceType.QUEUE,      ("kafka", "rabbit", "queue", "broker")),
            (ExternalServiceType.SEARCH,     ("opensearch", "elasticsearch", "search")),
            (ExternalServiceType.TRACING,    ("jaeger", "zipkin", "tempo", "tracing")),
            (ExternalServiceType.MONITORING, ("grafana", "prometheus", "monitoring")),
        ]
        for svc in new_services:
            _n_lc = svc.name.lower()
            if _n_lc in existing_ext:
                continue
            for _stype, _tokens in _NAME_EXT_RULES:
                if any(_tok in _n_lc for _tok in _tokens):
                    ext_svcs.append(ExternalService(type=_stype, name=svc.name, version=""))
                    existing_ext.add(_n_lc)
                    break

        # ── Shape G: env-var connection strings → service↔external edges ──
        # When a service has a `MONGO_URI`, `DATABASE_URL`, `REDIS_URL`,
        # `KAFKA_BROKERS`, etc. env var, the runtime resolves it against
        # a managed service (DB / cache / queue / storage), NOT another
        # microservice.  These should produce edges from the internal
        # service to the corresponding external_services entry — fixing
        # the long-standing gap where `mongodb` was detected as
        # ExternalService but no service linked to it in the architecture
        # graph (ProjetTest case).
        #
        # Also synthesises a new ExternalService when an env-var of this
        # shape exists but no matching external service has been detected
        # yet (e.g. `POSTGRES_URL` on a service whose name doesn't trigger
        # the name-token rules above).
        try:
            # (env-var-pattern → (ExternalServiceType, subtype, default_name))
            # `default_name` is what we'll synthesise if no ext_svc with
            # matching subtype already exists.  Empty subtype means "DB
            # of unspecified flavour" — IaC stays generic.
            _GENERIC_CONN: list[tuple[str, ExternalServiceType, str, str]] = [
                # Databases
                (r"^DATABASE_URL$",          ExternalServiceType.DATABASE, "",         ""),
                (r"^DB_URL$",                 ExternalServiceType.DATABASE, "",         ""),
                (r"^DB_HOST$",                ExternalServiceType.DATABASE, "",         ""),
                (r"^DB_CONNECTION_STRING$",   ExternalServiceType.DATABASE, "",         ""),
                (r"^MONGO_URI$",              ExternalServiceType.DATABASE, "mongodb",  "mongodb"),
                (r"^MONGODB_URI$",            ExternalServiceType.DATABASE, "mongodb",  "mongodb"),
                (r"^MONGO_URL$",              ExternalServiceType.DATABASE, "mongodb",  "mongodb"),
                (r"^MONGODB_URL$",            ExternalServiceType.DATABASE, "mongodb",  "mongodb"),
                (r"^POSTGRES_URL$",           ExternalServiceType.DATABASE, "postgres", "postgres"),
                (r"^POSTGRESQL_URL$",         ExternalServiceType.DATABASE, "postgres", "postgres"),
                (r"^MYSQL_URL$",              ExternalServiceType.DATABASE, "mysql",    "mysql"),
                # Cache
                (r"^REDIS_URL$",              ExternalServiceType.CACHE,    "redis",    "redis"),
                (r"^REDIS_HOST$",             ExternalServiceType.CACHE,    "redis",    "redis"),
                (r"^CACHE_URL$",              ExternalServiceType.CACHE,    "",         ""),
                (r"^MEMCACHED_URL$",          ExternalServiceType.CACHE,    "memcached", "memcached"),
                # Queue / messaging
                (r"^KAFKA_BROKERS$",          ExternalServiceType.QUEUE,    "kafka",    "kafka"),
                (r"^KAFKA_BOOTSTRAP_SERVERS$", ExternalServiceType.QUEUE,    "kafka",    "kafka"),
                (r"^RABBITMQ_URL$",           ExternalServiceType.QUEUE,    "rabbitmq", "rabbitmq"),
                (r"^AMQP_URL$",                ExternalServiceType.QUEUE,    "amqp",     "rabbitmq"),
                (r"^NATS_URL$",               ExternalServiceType.QUEUE,    "nats",     "nats"),
                # Storage
                (r"^S3_BUCKET$",              ExternalServiceType.STORAGE,  "s3",       ""),
                (r"^AWS_BUCKET$",             ExternalServiceType.STORAGE,  "s3",       ""),
                (r"^BUCKET_NAME$",            ExternalServiceType.STORAGE,  "",         ""),
                (r"^GCS_BUCKET$",             ExternalServiceType.STORAGE,  "gcs",      ""),
                (r"^BLOB_CONTAINER$",         ExternalServiceType.STORAGE,  "blob",     ""),
                # Search
                (r"^ELASTICSEARCH_URL$",      ExternalServiceType.SEARCH,   "elasticsearch", "elasticsearch"),
                (r"^OPENSEARCH_URL$",         ExternalServiceType.SEARCH,   "opensearch",    "opensearch"),
            ]
            _GENERIC_CONN_COMPILED = [
                (re.compile(p), t, sub, n) for p, t, sub, n in _GENERIC_CONN
            ]

            # Build per-service env map (same source set the env-var
            # wiring detector already uses).
            _conn_env: dict[str, dict[str, str]] = {}
            _ts_g = tool_artifacts.get("services") or {}
            if isinstance(_ts_g, dict):
                for _sn, _sp in _ts_g.items():
                    if not isinstance(_sp, dict):
                        continue
                    _se = (_sp.get("config") or {}).get("environment") or {}
                    if isinstance(_se, dict):
                        _conn_env.setdefault(_sn, {}).update(
                            {str(k): str(v) for k, v in _se.items()}
                        )
                    elif isinstance(_se, list):
                        for _entry in _se:
                            _es = str(_entry)
                            if "=" in _es:
                                _k, _v = _es.split("=", 1)
                                _conn_env.setdefault(_sn, {})[_k.strip()] = _v.strip()
            for _svc in new_services:
                _df_env = (
                    getattr(getattr(_svc, "dockerfile_facts", None), "env", None)
                    or {}
                )
                if _df_env:
                    _conn_env.setdefault(_svc.name, {}).update(_df_env)
            # Also pull from config_facts (which carries .env files).
            for _scfg_name, _scfg_blob in ((config_facts or {}).get("services") or {}).items():
                if not isinstance(_scfg_blob, dict):
                    continue
                _ev = _scfg_blob.get("env_vars") or _scfg_blob.get("env") or {}
                if isinstance(_ev, dict):
                    _conn_env.setdefault(_scfg_name, {}).update(
                        {str(k): str(v) for k, v in _ev.items()}
                    )

            # Index external services by subtype + name for quick lookup.
            _ext_by_subtype = {e.subtype.lower(): e for e in ext_svcs if e.subtype}
            _ext_by_name    = {e.name.lower(): e for e in ext_svcs}
            _g_wired = 0
            _g_synth = 0
            for _src_svc, _envmap in _conn_env.items():
                # _src_svc must be a known internal service
                if not any(s.name == _src_svc for s in new_services):
                    continue
                _src_lc = _src_svc.lower()
                for _key in _envmap:
                    for _re_pat, _ext_type, _subtype, _dflt_name in _GENERIC_CONN_COMPILED:
                        if not _re_pat.match(_key):
                            continue
                        # Find or synthesise the external service.
                        _target_ext = None
                        if _subtype and _subtype.lower() in _ext_by_subtype:
                            _target_ext = _ext_by_subtype[_subtype.lower()]
                        elif _dflt_name and _dflt_name.lower() in _ext_by_name:
                            _target_ext = _ext_by_name[_dflt_name.lower()]
                        if _target_ext is None and _dflt_name:
                            # Synthesise: e.g. `MONGO_URI` on a repo
                            # without an env-prefix detection.
                            _target_ext = ExternalService(
                                type=_ext_type, name=_dflt_name,
                                version="", subtype=_subtype,
                                source=f"env-var:{_key}",
                            )
                            ext_svcs.append(_target_ext)
                            _ext_by_subtype[_subtype.lower()] = _target_ext
                            _ext_by_name[_dflt_name.lower()] = _target_ext
                            existing_ext.add(_dflt_name.lower())
                            _g_synth += 1
                        if _target_ext is None:
                            break
                        # Emit edge src_svc → target_ext.name
                        _tgt_lc = _target_ext.name.lower()
                        _key_pair = (_src_lc, _tgt_lc)
                        if _key_pair in _existing_edge_keys:
                            break
                        _existing_edge_keys.add(_key_pair)
                        # Protocol/pattern keyed off the resource type.
                        _proto = {
                            ExternalServiceType.DATABASE: "tcp_db",
                            ExternalServiceType.CACHE:    "redis",
                            ExternalServiceType.QUEUE:    "amqp",
                            ExternalServiceType.STORAGE:  "https",
                            ExternalServiceType.SEARCH:   "http",
                        }.get(_ext_type, "tcp")
                        fixed_edges.append(ServiceEdge(
                            service_from=_src_svc,
                            service_to=_target_ext.name,
                            protocol=_proto,
                            frequency_per_sec=1.0,
                            data_size_kb=2.0,
                            is_critical=(_ext_type in (
                                ExternalServiceType.DATABASE,
                                ExternalServiceType.QUEUE,
                            )),
                            communication_pattern="sync_external",
                            avg_latency_ms=5.0,
                            p99_latency_ms=20.0,
                            request_size_kb=1.0,
                            response_size_kb=2.0,
                        ))
                        _g_wired += 1
                        break  # one match per env-var key is enough
            logger.info(
                "[code_intelligence] Shape G env-conn edges: derived %d "
                "service→external edge(s); synthesised %d ExternalService(s)",
                _g_wired, _g_synth,
            )
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] Shape G env-conn detection failed: %r",
                _exc,
            )

        # ── Shape J: SDK-package naming → service edges ────────────────────
        # When emailservice depends on `cartservice-client` / `@acme/user-sdk`
        # / `payments_pb`, the package name itself encodes the producer.  This
        # catches code-gen client packages whose `own_package` doesn't trip
        # Shape D (the SDK is published under a different namespace than the
        # producer's source tree), and vendored type packages that wrap proto
        # files without the suffix conventions Shape A keys off.
        #
        # Pure host (no sandbox change): walks each service's
        # `code_analysis.external_packages` against a small set of suffix
        # patterns.  Captured name fuzzy-matches against service names
        # (with the trailing 'service' tolerated either way) and against
        # each service's `own_package` so monorepo packages count too.
        #
        # NOTE: a full contract-file ownership detector (which would also
        # walk for `*.proto` / `openapi.{yaml,json}` files) needs sandbox
        # enumeration that's not available in `_assemble_report`.  Adding
        # that as Shape J-extended would be the natural next step in the
        # SAME rebuild round as a future scip_index.py extension.
        try:
            # Suffix patterns indicating "client SDK package for some service":
            # group(1) captures the SERVICE-NAME prefix; group(2) is the
            # SDK-flavour suffix (just for logging/evidence).
            _SDK_PKG_RES = [
                # bare:  cartservice-client, payments_sdk, foo-api, bar-proto
                re.compile(
                    r"^([A-Za-z][A-Za-z0-9_-]+?)"
                    r"[_-](client|sdk|api|proto|protos|stub|grpc|gen|types)$",
                ),
                # scoped: @acme/cart-client, @org/payments-sdk
                re.compile(
                    r"^@[A-Za-z0-9_-]+/"
                    r"([A-Za-z][A-Za-z0-9_-]+?)"
                    r"[_-](client|sdk|api|proto|protos|stub|grpc|gen|types)$",
                ),
            ]

            # Build {fuzzy_key: service_name}: every service name + its
            # `service`-suffix-stripped variant + every own_package.
            _name_lookup_j: dict[str, str] = {}
            for _s in new_services:
                _nl = _s.name.lower()
                _name_lookup_j[_nl] = _s.name
                if _nl.endswith("service") and len(_nl) > 7:
                    _name_lookup_j[_nl[:-7]] = _s.name
                if "-" in _nl or "_" in _nl:
                    _name_lookup_j[_nl.replace("-", "").replace("_", "")] = _s.name
            for _scip_path, _facts_j in ((scip_facts or {}).get("services") or {}).items():
                if not isinstance(_facts_j, dict):
                    continue
                _own = (_facts_j.get("own_package") or "").lower()
                if not _own:
                    continue
                _norm = _scip_path.replace("\\", "/").strip("/")
                for _s in new_services:
                    _sp = (_s.path or "").replace("\\", "/").strip("/")
                    if _sp == _norm or (_norm == "" and not _sp):
                        _name_lookup_j[_own] = _s.name
                        break

            def _match_sdk_name(name: str) -> str | None:
                _n = name.lower().replace("-", "").replace("_", "")
                if _n in _name_lookup_j:
                    return _name_lookup_j[_n]
                # Try suffix `service` either way.
                if _n + "service" in _name_lookup_j:
                    return _name_lookup_j[_n + "service"]
                # Longest-substring fallback against known names.
                _best = None
                _best_len = 0
                for _k, _v in _name_lookup_j.items():
                    if _k and _k in _n and len(_k) > _best_len:
                        _best = _v
                        _best_len = len(_k)
                return _best

            _j_wired = 0
            for _src_svc in new_services:
                _ca = getattr(_src_svc, "code_analysis", None)
                if _ca is None:
                    continue
                _ext_pkgs = getattr(_ca, "external_packages", None) or []
                _src_lc = _src_svc.name.lower()
                for _pkg in _ext_pkgs:
                    if not isinstance(_pkg, str) or not _pkg:
                        continue
                    _matched_target = None
                    for _re_pat in _SDK_PKG_RES:
                        _m = _re_pat.match(_pkg)
                        if not _m:
                            continue
                        _captured = _m.group(1)
                        _matched_target = _match_sdk_name(_captured)
                        if _matched_target:
                            break
                    if not _matched_target or _matched_target.lower() == _src_lc:
                        continue
                    _key_pair = (_src_lc, _matched_target.lower())
                    if _key_pair in _existing_edge_keys:
                        continue
                    _existing_edge_keys.add(_key_pair)
                    fixed_edges.append(ServiceEdge(
                        service_from=_src_svc.name,
                        service_to=_matched_target,
                        # SDK-package coupling — treat as gRPC by default
                        # since most code-gen client SDKs back gRPC.  Could
                        # be refined per-suffix later.
                        protocol="grpc",
                        frequency_per_sec=1.0,
                        data_size_kb=2.0,
                        is_critical=True,
                        communication_pattern="sync_grpc",
                        avg_latency_ms=5.0,
                        p99_latency_ms=20.0,
                        request_size_kb=1.0,
                        response_size_kb=2.0,
                    ))
                    _j_wired += 1
            logger.info(
                "[code_intelligence] Shape J SDK-package edges: "
                "derived %d edge(s) from service-SDK naming conventions",
                _j_wired,
            )
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] Shape J SDK-package detection failed: %r",
                _exc,
            )

        # ── Shape E: Pub/Sub topic correlation across services ─────────────
        # Each service emits `topic_constants` = { topic: {role, file, line} }
        # via the sandbox (SCIP-side scan of source files for topic-name
        # literals on publish/subscribe-context lines).  Cross-reference
        # publishers vs subscribers of the same topic to derive directed
        # messaging edges.  High precision: a topic referenced ONLY in
        # one service produces no edge — the correlator's join filter is
        # the precision mechanism.
        #
        # Also populates `messaging_topology` entries so the architecture
        # proposer / iac_generator can emit topic provisioning (Kafka
        # topics, SNS/SQS, EventBridge buses, Cloud Pub/Sub).
        try:
            # Read directly from scip_facts (same source-of-truth pattern
            # as Shapes A and B/D — avoids dependence on code_analysis
            # being committed yet).
            _scip_services_raw_e = (scip_facts or {}).get("services") or {}
            _path_to_name_e: dict[str, str] = {}
            for _s in new_services:
                _sp = (_s.path or "").replace("\\", "/").strip("/")
                if _sp:
                    _path_to_name_e[_sp] = _s.name
                elif new_services:
                    _path_to_name_e[""] = _s.name
            # topic → ({publisher_names}, {subscriber_names})
            _topic_pub: dict[str, set[str]] = {}
            _topic_sub: dict[str, set[str]] = {}
            _topic_evidence: dict[str, list[tuple[str, str, int]]] = {}
            _topic_scanned = 0
            for _scip_path, _facts_e in _scip_services_raw_e.items():
                if not isinstance(_facts_e, dict):
                    continue
                _tc = _facts_e.get("topic_constants") or {}
                if not isinstance(_tc, dict) or not _tc:
                    continue
                _norm = _scip_path.replace("\\", "/").strip("/")
                _svc_name = _path_to_name_e.get(_norm)
                if not _svc_name and _norm == "" and new_services:
                    _svc_name = new_services[0].name
                if not _svc_name:
                    continue
                for _topic, _info in _tc.items():
                    if not isinstance(_info, dict):
                        continue
                    _role = (_info.get("role") or "").lower()
                    _topic_scanned += 1
                    if _role in ("pub", "both"):
                        _topic_pub.setdefault(_topic, set()).add(_svc_name)
                    if _role in ("sub", "both"):
                        _topic_sub.setdefault(_topic, set()).add(_svc_name)
                    _topic_evidence.setdefault(_topic, []).append(
                        (_svc_name, _info.get("file", ""), int(_info.get("line", 0) or 0)),
                    )
            _e_wired = 0
            _topics_correlated = 0
            for _topic, _pubs in _topic_pub.items():
                _subs = _topic_sub.get(_topic) or set()
                if not _subs:
                    continue
                _topics_correlated += 1
                for _pub in _pubs:
                    for _sub in _subs:
                        if _pub == _sub:
                            continue
                        _key_pair = (_pub.lower(), _sub.lower())
                        if _key_pair in _existing_edge_keys:
                            continue
                        _existing_edge_keys.add(_key_pair)
                        fixed_edges.append(ServiceEdge(
                            service_from=_pub,
                            service_to=_sub,
                            protocol="messaging",
                            frequency_per_sec=1.0,
                            data_size_kb=2.0,
                            is_critical=False,
                            communication_pattern="async_pubsub",
                            avg_latency_ms=50.0,
                            p99_latency_ms=200.0,
                            request_size_kb=1.0,
                            response_size_kb=0.0,
                        ))
                        _e_wired += 1
            # Collect topic→pubsub-record into a local for later merge into
            # `messaging_topology` (declared further down in section 9f).
            # Function-scope means the variable stays visible there.
            _shape_e_topics_for_messaging: list[dict] = []
            for _topic in (set(_topic_pub) | set(_topic_sub)):
                _pubs = sorted(_topic_pub.get(_topic) or set())
                _subs = sorted(_topic_sub.get(_topic) or set())
                if not (_pubs or _subs):
                    continue
                _shape_e_topics_for_messaging.append({
                    "topic": _topic,
                    "protocol": "pubsub",
                    "publishers": [{"service": p} for p in _pubs],
                    "subscribers": [{"service": s} for s in _subs],
                    "orphan_endpoints": [],
                })
            logger.info(
                "[code_intelligence] Shape E pub/sub: scanned %d topic ref(s) "
                "across %d service(s); %d topics correlated; derived %d edge(s)",
                _topic_scanned, len(new_services),
                _topics_correlated, _e_wired,
            )
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] Shape E pub/sub correlation failed: %r",
                _exc,
            )
            _shape_e_topics_for_messaging = []

        # ── 6. Languages ───────────────────────────────────────────────────────
        _NON_LANGUAGES = {
            "dockerfile", "makefile", "jinja", "cmake", "shell", "batchfile",
            "css", "scss", "less", "html", "svg", "yaml", "json", "toml",
            "markdown", "text", "nix", "hcl", "terraform",
            "procfile", "dotenv", "editorconfig", "ignore list", "gitignore",
        }
        api_langs = prefetched_meta.get("languages", {})
        _seen_langs: set[str] = set()
        languages: list[str] = []
        for _lang in (api_langs.keys() if isinstance(api_langs, dict) else []):
            if _lang.lower() not in _NON_LANGUAGES and _lang.lower() not in _seen_langs:
                _seen_langs.add(_lang.lower())
                languages.append(_lang)
        primary_language = (
            prefetched_meta.get("primary_language", "") or (languages[0] if languages else "")
        )

        # ── 7. Runtime versions / frameworks / package managers ────────────────
        _VALID_LANG_RV = {
            "python", "typescript", "javascript", "go", "java", "kotlin",
            "c#", "ruby", "php", "rust", "elixir", "erlang", "swift",
            "c++", "scala", "haskell", "perl", "r", "dart", "lua",
        }
        _DOTTED_VERSION_LANGS = {
            "kotlin", "elixir", "erlang", "rust", "php", "ruby", "swift",
            "haskell", "scala", "perl", "dart", "lua", "c++", "c#",
        }
        _default_pm_map: dict[str, str] = {
            "Go": "go mod",     "Python": "pip",     "JavaScript": "npm",
            "TypeScript": "npm","Java": "maven",      "Kotlin": "gradle",
            "C#": "nuget",      "PHP": "composer",   "Ruby": "bundler",
            "Rust": "cargo",    "Elixir": "mix",     "C++": "cmake",
        }
        runtime_versions: dict[str, str] = {}
        _framework_sets: dict[str, set[str]] = {}
        package_managers: dict[str, str] = {}

        for det in (parsed_service_data or {}).values():
            lang = det.get("language", "")
            ver  = det.get("runtime_version", "")
            fw   = det.get("framework", "")
            if lang:
                if (ver
                        and lang.lower() in _VALID_LANG_RV
                        and lang not in {"TypeScript", "Kotlin", "C++"}
                        and str(ver).lower() not in ("none", "unknown", "")
                        and str(ver)[0].isdigit()
                        and (lang.lower() not in _DOTTED_VERSION_LANGS or "." in str(ver))
                        and lang not in runtime_versions):
                    runtime_versions[lang] = ver
                if fw and fw.lower() not in ("none", "unknown"):
                    _framework_sets.setdefault(lang, set()).add(fw)
                if lang not in package_managers and lang in _default_pm_map:
                    package_managers[lang] = _default_pm_map[lang]

        frameworks = {
            lang: ", ".join(sorted(vals))
            for lang, vals in _framework_sets.items()
            if vals
        }

        # ── 8. Dependencies ────────────────────────────────────────────────────
        sbom_packages = tool_artifacts.get("sbom_packages") or []
        _SBOM_ECOSYSTEM: dict[str, str] = {
            "python": "python", "pip": "python", "wheel": "python", "egg": "python",
            "npm": "node", "yarn": "node", "go-module": "go", "gem": "ruby",
            "cargo": "rust", "rust-crate": "rust",
            "java-archive": "java", "maven-jar": "java", "jar": "java",
            "php-composer": "php", "dotnet": "dotnet",
        }
        if sbom_packages:
            _deps_by_eco: dict[str, dict[str, str]] = {}
            for _pkg in sbom_packages:
                _pname = _pkg.get("name", "")
                _pver  = _pkg.get("version", "")
                _ptype = (_pkg.get("type", "") or "").lower()
                if not _pname:
                    continue
                _eco = _SBOM_ECOSYSTEM.get(_ptype, _ptype) or "other"
                _deps_by_eco.setdefault(_eco, {})[_pname] = _pver
            dependencies: dict[str, Any] = dict(_deps_by_eco) if _deps_by_eco else {}
        else:
            _flat: dict[str, str] = {}
            for svc in new_services:
                for dep_name, dep_ver in svc.dependencies.items():
                    if dep_name and dep_name not in _flat:
                        _flat[dep_name] = dep_ver or ""
            dependencies = _flat

        # ── 9. Env vars / config specs from compose skeleton ───────────────────
        config_specs: list[ConfigSpec] = []
        existing_config_names: set[str] = set()
        required_env_vars: set[str] = set()
        optional_env_vars: set[str] = set()

        _compose_services = tool_artifacts.get("services") or {}
        if isinstance(_compose_services, dict):
            for _svc_name, _payload in _compose_services.items():
                if not isinstance(_payload, dict):
                    continue
                _cfg = _payload.get("config") or {}
                if not isinstance(_cfg, dict):
                    continue
                _env_entries = _cfg.get("environment") or []
                _vol_entries = _cfg.get("volumes") or []
                _env_map: dict[str, str] = {}
                _iter_env = (
                    [f"{k}={v}" for k, v in _env_entries.items()]
                    if isinstance(_env_entries, dict)
                    else [str(e) for e in _env_entries]
                )
                for _entry in _iter_env:
                    _key = _entry.split("=", 1)[0].strip()
                    if not _key:
                        continue
                    _env_map[_key] = _entry.split("=", 1)[1].strip() if "=" in _entry else ""
                    for _m in re.finditer(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-[^}]*)?\}", _entry):
                        _var = _m.group(1)
                        if ":-" in _m.group(0):
                            optional_env_vars.add(_var)
                        else:
                            required_env_vars.add(_var)
                _mounted_files: dict[str, str] = {}
                for _vol in (_vol_entries if isinstance(_vol_entries, list) else []):
                    _vol_s = str(_vol)
                    if ":" not in _vol_s:
                        continue
                    _src, _dst = _vol_s.split(":", 1)
                    _src = _src.strip()
                    _dst = _dst.split(":", 1)[0].strip()
                    if _src.startswith("./") or _src.startswith("../") or "/" in _src:
                        _mounted_files[_src] = _dst
                if (_env_map or _mounted_files) and _svc_name not in existing_config_names:
                    config_specs.append(ConfigSpec(
                        name=str(_svc_name), type="configmap",
                        keys=_mounted_files, env_vars=_env_map,
                    ))
                    existing_config_names.add(str(_svc_name))

        # ── 9b. AST-derived facts (tree-sitter) ────────────────────────────────
        # Merges precedence: AST > compose env > regex.  AST sees default args
        # so its required/optional split is the most accurate signal.
        _ast_services = (ast_facts or {}).get("services") or {}
        if isinstance(_ast_services, dict) and _ast_services:
            # Path → ServiceInfo lookup for per-service merging
            _svc_by_path: dict[str, int] = {}
            for _i, _s in enumerate(new_services):
                if _s.path:
                    _svc_by_path[_s.path.replace("\\", "/").strip("/")] = _i

            for _ast_path, _facts in _ast_services.items():
                if not isinstance(_facts, dict):
                    continue
                _ev = _facts.get("env_vars") or {}
                for _item in (_ev.get("required") or []):
                    _n = (_item or {}).get("name")
                    if _n:
                        required_env_vars.add(_n)
                        optional_env_vars.discard(_n)  # AST evidence of no default wins
                for _item in (_ev.get("optional") or []):
                    _n = (_item or {}).get("name")
                    if _n and _n not in required_env_vars:
                        optional_env_vars.add(_n)

                # Per-service merge: ports, framework
                _key = _ast_path.replace("\\", "/").strip("/")
                _idx = _svc_by_path.get(_key)
                if _idx is None:
                    continue
                _svc = new_services[_idx]
                _ast_ports = [
                    int(p.get("value")) for p in (_facts.get("ports") or [])
                    if isinstance(p, dict) and isinstance(p.get("value"), int)
                ]
                if _ast_ports:
                    _merged_ports = list(_svc.exposed_ports or [])
                    for _p in _ast_ports:
                        if _p not in _merged_ports:
                            _merged_ports.append(_p)
                    _svc = _svc.model_copy(update={"exposed_ports": _merged_ports})

                # Framework: AST wins when it found one and service didn't have one
                _ast_fws = _facts.get("frameworks") or []
                if not _svc.framework and _ast_fws:
                    _fw_name = (_ast_fws[0] or {}).get("name")
                    if _fw_name:
                        _svc = _svc.model_copy(update={"framework": _fw_name})

                new_services[_idx] = _svc

            # Refresh top-level frameworks dict so AST-detected frameworks
            # appear at the report level too.
            for _s in new_services:
                if _s.framework and _s.language:
                    _framework_sets.setdefault(_s.language, set()).add(_s.framework)
            frameworks = {
                lang: ", ".join(sorted(vals))
                for lang, vals in _framework_sets.items()
                if vals
            }

        # ── 9c. SCIP-derived facts (symbol + xref graph) ───────────────────────
        # Augments the report with SCIP signals — most don't replace AST/regex
        # data, they add structural truth: entry modules, dead deps, cloud-SDK
        # call sites with caller granularity, and an import graph that downstream
        # synthesizers (Dockerfile CMD, Terraform IAM scoping) can consume.
        _scip_services = (scip_facts or {}).get("services") or {}
        if isinstance(_scip_services, dict) and _scip_services:
            _svc_by_path: dict[str, int] = {}
            for _i, _s in enumerate(new_services):
                if _s.path:
                    _svc_by_path[_s.path.replace("\\", "/").strip("/")] = _i

            # Per-service dep-install + indexer summary.  Fires for EVERY
            # SCIP-attempted service regardless of whether the indexer
            # succeeded — that's how we see why scip-go / scip-java / etc.
            # produced no code_analysis for 8 of 12 microservices-demo
            # services after the dep-install change landed.
            for _scip_path, _facts in _scip_services.items():
                if not isinstance(_facts, dict):
                    continue
                _dep_ms = _facts.get("dep_install_duration_ms", 0)
                _dep_sum = _facts.get("dep_install_summary") or ""
                _ok = bool(_facts.get("indexer_ok"))
                _err = _facts.get("error") or ""
                logger.info(
                    "[code_intelligence] scip[%s]: lang=%s indexer_ok=%s "
                    "files=%d dep=%dms (%s) err=%r",
                    _scip_path,
                    _facts.get("language") or "?",
                    _ok,
                    _facts.get("files_indexed", 0),
                    _dep_ms,
                    _dep_sum[:80] if _dep_sum else "none",
                    _err[:80] if _err else "",
                )

            for _scip_path, _facts in _scip_services.items():
                if not isinstance(_facts, dict) or not _facts.get("indexer_ok"):
                    continue

                # Cloud SDK call sites → mark service as needing the provider.
                # Each site is (provider, symbol, file, line, caller); we just
                # need provider-level presence for now (Terraform synthesis
                # picks the actual IAM scope later from the call-site list).
                _key = _scip_path.replace("\\", "/").strip("/")
                _idx = _svc_by_path.get(_key)
                if _idx is None:
                    continue
                _svc = new_services[_idx]

                # Refine primary_entry_module using AST framework data:
                # for FastAPI / Flask / Express / etc., the *runtime* entry
                # is wherever the framework is instantiated, not just the
                # file with no incoming imports.  SCIP's primary_entry was
                # picking `app/initial_data.py` because `app/main.py` is
                # imported by tests, so it didn't qualify as an "entry
                # module" in the no-incoming-imports sense.
                _scip_primary = _facts.get("primary_entry_module")
                _ast_svc = (
                    (ast_facts or {}).get("services") or {}
                ).get(_scip_path) or {}
                _fw_files = [
                    fw.get("file") for fw in (_ast_svc.get("frameworks") or [])
                    if isinstance(fw, dict) and fw.get("file")
                ]
                # Prefer AST-framework file over SCIP's heuristic pick.
                _primary = _fw_files[0] if _fw_files else _scip_primary

                # Populate the typed CodeAnalysis submodel on the service.
                # (Replaces the older `dependencies["__scip__"]` JSON-string
                # hack — downstream synthesizers now get a typed object.)
                from backend.shared.schemas.pipeline_state import CodeAnalysis
                # Shape-A cross-service signal extraction.  `rpc_client_refs`
                # is the sandbox's filtered map {ClassName: {file,line,package}}.
                # We only need the class names for the edge resolver — the
                # call-site location is preserved as metadata for future
                # CodeReference generation.
                _rpc_refs = _facts.get("rpc_client_refs") or {}
                _rpc_classes = sorted(_rpc_refs.keys()) if isinstance(_rpc_refs, dict) else []
                # Shape-B/D: package → [class_names], already serialised
                # as a plain dict from the sandbox.  Filter out packages
                # that can NEVER resolve to a sibling service and only add
                # noise to the report + waste Shape-B/D resolver cycles:
                #   * language-builtin pseudo-packages (the SCIP indexer
                #     emits `typescript`/`python`/`go`/`java` buckets for
                #     stdlib types like JSON / Object / String / FormData),
                #   * type-only declaration packages (`@types/*`),
                #   * framework asset/styling helpers that ship no callable
                #     service surface (`@next/font`, `next/font`).
                # These are exactly the kind of analysis byproducts that
                # don't help any later (Dockerfile/K8s/Terraform) stage.
                _FOREIGN_NOISE_PKGS = {
                    "typescript", "javascript", "python", "go", "golang",
                    "java", "ruby", "rust", "stdlib", "builtins", "node",
                }
                def _is_noise_pkg(p: str) -> bool:
                    pl = p.lower()
                    return (pl in _FOREIGN_NOISE_PKGS
                            or pl.startswith("@types/")
                            or pl in ("@next/font", "next/font"))
                _foreign = _facts.get("foreign_class_refs") or {}
                _foreign = (
                    {str(p): sorted(cs) for p, cs in _foreign.items()
                     if isinstance(cs, (list, set, tuple))
                     and not _is_noise_pkg(str(p))}
                    if isinstance(_foreign, dict) else {}
                )
                # Shape-E: topic_constants is {topic: {role, file, line}}.
                # Pass through as-is; host correlator runs over the full set.
                _topics = _facts.get("topic_constants") or {}
                _topics = (
                    {str(k): dict(v) for k, v in _topics.items()
                     if isinstance(v, dict)}
                    if isinstance(_topics, dict) else {}
                )
                _code_analysis = CodeAnalysis(
                    language               = _facts.get("language") or "",
                    files_indexed          = _facts.get("files_indexed", 0),
                    indexer_duration_ms    = _facts.get("duration_ms", 0),
                    own_package            = _facts.get("own_package") or "",
                    primary_entry_module   = _primary,
                    entry_modules          = list(_facts.get("entry_modules") or []),
                    external_packages      = list(_facts.get("external_packages") or []),
                    # `dead_deps` (declared-but-unimported packages) is kept
                    # as a potential image-slimming signal, but we strip the
                    # dev/build/lint/test tooling that dominates it and is
                    # both unreliable (e.g. react-dom flagged "dead" though
                    # Next.js uses it internally) and useless to the runtime
                    # image (these never ship in production anyway).
                    dead_deps              = _filter_dead_deps(_facts.get("dead_deps") or []),
                    import_edge_count      = _facts.get("import_edge_count", 0),
                    cloud_sdk_call_count   = len(_facts.get("cloud_sdk_call_sites") or []),
                    call_graph_edges       = _facts.get("call_graph_edge_count", 0),
                    rpc_client_symbols     = _rpc_classes,
                    foreign_class_refs     = _foreign,
                    topic_constants        = _topics,
                    # Per-service dep-install diagnostics surfaced from
                    # scip_index.py's _install_deps step.  Empty when SCIP
                    # ran on a language without a dep install path or when
                    # the rebuild predates the dep-install feature.
                    dep_install_duration_ms = _facts.get("dep_install_duration_ms", 0),
                    dep_install_summary    = _facts.get("dep_install_summary") or "",
                )
                new_services[_idx] = _svc.model_copy(update={
                    "code_analysis": _code_analysis,
                })

        # ── 9d. Config-file facts (Phase 3) ────────────────────────────────────
        # Spring application.yml/properties, package.json scripts, .env
        # files, Procfile.  Merge precedence: AST > SCIP > config > regex.
        # Config files contribute facts AST can't see (Spring's server.port
        # lives in YAML, not Java code).  Now also carries
        # `ports` entries extracted from start/dev/serve script commands
        # via `_extract_port_from_command` (see config_parser.py).
        _cfg_services = (config_facts or {}).get("services") or {}
        _config_health_hint: str | None = None
        if isinstance(_cfg_services, dict) and _cfg_services:
            _svc_by_path_cfg: dict[str, int] = {}
            for _i, _s in enumerate(new_services):
                if _s.path:
                    _svc_by_path_cfg[_s.path.replace("\\", "/").strip("/")] = _i

            _CFG_EXT_TYPE: dict[str, ExternalServiceType] = {
                "database":   ExternalServiceType.DATABASE,
                "cache":      ExternalServiceType.CACHE,
                "messaging":  ExternalServiceType.QUEUE,
                "search":     ExternalServiceType.SEARCH,
                "storage":    ExternalServiceType.STORAGE,
                "monitoring": ExternalServiceType.MONITORING,
                "tracing":    ExternalServiceType.TRACING,
            }

            for _cfg_path, _cfacts in _cfg_services.items():
                if not isinstance(_cfacts, dict) or _cfacts.get("error"):
                    continue

                # Spring placeholder refs `${POSTGRES_HOST:localhost}` →
                # env var with default = optional, no default = required.
                for _ref in (_cfacts.get("env_refs") or []):
                    _n = (_ref or {}).get("name")
                    if not _n:
                        continue
                    _d = _ref.get("default")
                    if _d is not None:
                        if _n not in required_env_vars:
                            optional_env_vars.add(_n)
                    else:
                        required_env_vars.add(_n)
                        optional_env_vars.discard(_n)

                # `.env` / `.env.example` keys.  Empty value → likely secret
                # placeholder (required).  Concrete value → optional.
                for _n, _v in (_cfacts.get("env_examples") or {}).items():
                    if _n in required_env_vars or _n in optional_env_vars:
                        continue
                    if _v == "":
                        required_env_vars.add(_n)
                    else:
                        optional_env_vars.add(_n)

                # External services from Spring config (datasource, redis,
                # kafka, etc.) — merged into the existing ext_svcs list.
                for _ext in (_cfacts.get("external_services") or []):
                    _t = (_ext or {}).get("type")
                    _sub = (_ext or {}).get("subtype")
                    _ext_type = _CFG_EXT_TYPE.get(str(_t).lower()) if _t else None
                    if _ext_type is None:
                        continue
                    _ext_name = (_sub or _t or "").strip().lower()
                    if not _ext_name or _ext_name in existing_ext:
                        continue
                    ext_svcs.append(ExternalService(
                        type=_ext_type, name=_ext_name, version="",
                    ))
                    existing_ext.add(_ext_name)

                # Spring actuator → /actuator/health (Step 14 consults this).
                _mgmt = _cfacts.get("management") or {}
                _endpoints = _mgmt.get("endpoints_exposed") or []
                if "health" in _endpoints or "*" in _endpoints:
                    _config_health_hint = "/actuator/health"

                # Per-service: merge ports + fill start/build commands.
                _key = _cfg_path.replace("\\", "/").strip("/")
                _idx = _svc_by_path_cfg.get(_key)
                if _idx is None:
                    continue
                _svc = new_services[_idx]
                _updates: dict[str, Any] = {}

                # Ports — includes both YAML-derived (server.port) AND
                # command-derived (parsed from package.json scripts /
                # Procfile entries by config_parser).
                _cfg_ports = [
                    p["value"] for p in (_cfacts.get("ports") or [])
                    if isinstance(p, dict) and isinstance(p.get("value"), int)
                ]
                if _cfg_ports:
                    _merged_ports = list(_svc.exposed_ports or [])
                    for _p in _cfg_ports:
                        if _p not in _merged_ports:
                            _merged_ports.append(_p)
                    _updates["exposed_ports"] = _merged_ports

                _scripts = _cfacts.get("scripts") or {}
                _start_cmd = (
                    _scripts.get("start") or _scripts.get("serve")
                    or _scripts.get("run") or ""
                ).strip()
                _build_cmd = (_scripts.get("build") or "").strip()
                if _start_cmd and not (_svc.start_command or "").strip():
                    _updates["start_command"] = _start_cmd
                if _start_cmd and not (_svc.entry_point or "").strip():
                    _updates["entry_point"] = _start_cmd
                if _build_cmd and not (_svc.build_command or "").strip():
                    _updates["build_command"] = _build_cmd

                if _updates:
                    new_services[_idx] = _svc.model_copy(update=_updates)

        # ── 9d-2. Env-var-prefix → external service inference ──────────────────
        # syft/compose/Spring-config only populate external_services for
        # specific stacks.  A FastAPI/Express/Go app that talks to Postgres
        # via `DATABASE_URL` / `POSTGRES_HOST` env vars otherwise yields an
        # empty external_services — which would make the Terraform/K8s
        # synthesizer omit the managed DB entirely.  This pass infers the
        # dependency *category + engine* purely from env-var naming
        # conventions, which works for every language/framework.  It does
        # NOT extract host/port (deferred — the synthesizer provisions a
        # fresh resource and injects the new endpoint; it doesn't reuse the
        # app's current connection target).
        #
        # Rules are ordered most-specific-first; first match wins per var.
        # (prefix-or-substring, ExternalServiceType, subtype)
        _ENV_EXT_RULES: list[tuple[str, "ExternalServiceType", str]] = [
            # Databases — engine matters for Terraform resource selection
            ("POSTGRES",     ExternalServiceType.DATABASE, "postgres"),
            ("POSTGRESQL",   ExternalServiceType.DATABASE, "postgres"),
            ("PGHOST",       ExternalServiceType.DATABASE, "postgres"),
            ("PGUSER",       ExternalServiceType.DATABASE, "postgres"),
            ("PGDATABASE",   ExternalServiceType.DATABASE, "postgres"),
            ("MYSQL",        ExternalServiceType.DATABASE, "mysql"),
            ("MARIADB",      ExternalServiceType.DATABASE, "mysql"),
            ("MONGO",        ExternalServiceType.DATABASE, "mongodb"),
            ("MONGODB",      ExternalServiceType.DATABASE, "mongodb"),
            ("COCKROACH",    ExternalServiceType.DATABASE, "cockroachdb"),
            ("MSSQL",        ExternalServiceType.DATABASE, "sqlserver"),
            ("SQLSERVER",    ExternalServiceType.DATABASE, "sqlserver"),
            ("ORACLE_",      ExternalServiceType.DATABASE, "oracle"),
            ("CASSANDRA",    ExternalServiceType.DATABASE, "cassandra"),
            ("DYNAMODB",     ExternalServiceType.DATABASE, "dynamodb"),
            ("COSMOS",       ExternalServiceType.DATABASE, "cosmosdb"),
            # Generic DATABASE_URL — engine unknown; classify by scheme later
            # if we ever sweep connection strings.  For now: DATABASE.
            ("DATABASE_URL", ExternalServiceType.DATABASE, ""),
            ("DB_HOST",      ExternalServiceType.DATABASE, ""),
            ("DB_PORT",      ExternalServiceType.DATABASE, ""),
            # Cache / in-memory
            ("REDIS",        ExternalServiceType.CACHE, "redis"),
            ("VALKEY",       ExternalServiceType.CACHE, "valkey"),
            ("MEMCACHED",    ExternalServiceType.CACHE, "memcached"),
            ("ELASTICACHE",  ExternalServiceType.CACHE, "redis"),
            # Message brokers / queues
            ("KAFKA",        ExternalServiceType.QUEUE, "kafka"),
            ("RABBITMQ",     ExternalServiceType.QUEUE, "rabbitmq"),
            ("AMQP",         ExternalServiceType.QUEUE, "rabbitmq"),
            ("NATS",         ExternalServiceType.QUEUE, "nats"),
            ("SQS_",         ExternalServiceType.QUEUE, "sqs"),
            ("SNS_",         ExternalServiceType.QUEUE, "sns"),
            ("PUBSUB",       ExternalServiceType.QUEUE, "gcp-pubsub"),
            ("EVENTHUB",     ExternalServiceType.QUEUE, "azure-eventhub"),
            ("SERVICEBUS",   ExternalServiceType.QUEUE, "azure-servicebus"),
            # Object / blob storage
            ("S3_",          ExternalServiceType.STORAGE, "s3"),
            ("AWS_S3",       ExternalServiceType.STORAGE, "s3"),
            ("BUCKET",       ExternalServiceType.STORAGE, "s3"),
            ("GCS_",         ExternalServiceType.STORAGE, "gcs"),
            ("AZURE_STORAGE", ExternalServiceType.STORAGE, "azure-blob"),
            ("BLOB_",        ExternalServiceType.STORAGE, "azure-blob"),
            ("MINIO",        ExternalServiceType.STORAGE, "s3"),
            # Search
            ("ELASTICSEARCH", ExternalServiceType.SEARCH, "elasticsearch"),
            ("OPENSEARCH",   ExternalServiceType.SEARCH, "opensearch"),
            ("ALGOLIA",      ExternalServiceType.SEARCH, "algolia"),
            ("MEILISEARCH",  ExternalServiceType.SEARCH, "meilisearch"),
            # Email
            ("SMTP",         ExternalServiceType.EMAIL, "smtp"),
            ("SENDGRID",     ExternalServiceType.EMAIL, "sendgrid"),
            ("MAILGUN",      ExternalServiceType.EMAIL, "mailgun"),
            ("SES_",         ExternalServiceType.EMAIL, "ses"),
            ("POSTMARK",     ExternalServiceType.EMAIL, "postmark"),
            # Monitoring / tracing
            ("SENTRY",       ExternalServiceType.MONITORING, "sentry"),
            ("DATADOG",      ExternalServiceType.MONITORING, "datadog"),
            ("NEWRELIC",     ExternalServiceType.MONITORING, "newrelic"),
            ("NEW_RELIC",    ExternalServiceType.MONITORING, "newrelic"),
            ("PROMETHEUS",   ExternalServiceType.MONITORING, "prometheus"),
            ("GRAFANA",      ExternalServiceType.MONITORING, "grafana"),
            ("OTEL_",        ExternalServiceType.TRACING, "opentelemetry"),
            ("JAEGER",       ExternalServiceType.TRACING, "jaeger"),
            ("ZIPKIN",       ExternalServiceType.TRACING, "zipkin"),
        ]

        # A CONCRETE datastore (compose / Step-9d / config — `source` not
        # `env-prefix:`) is authoritative.  An env-prefix heuristic for
        # the SAME datastore type is then redundant and would create a
        # duplicate ExternalService + duplicate PVC under a different
        # name (otel-demo: `astronomy-db` vs env `POSTGRES_*`,
        # `valkey-cart` vs `VALKEY_*`).  Suppress the generic env-prefix
        # entry unless it is a demonstrably DIFFERENT named store (both
        # subtypes known and disjoint — e.g. a concrete mysql + env
        # POSTGRES_*).  Repos with NO concrete store (FastAPI: postgres
        # only via POSTGRES_*) are unaffected — nothing to dedup against.
        _DATASTORE_TYPES = {"database", "cache", "queue", "search"}
        _concrete_ds: dict[str, set[str]] = {}
        for _e in ext_svcs:
            if (getattr(_e, "source", "") or "").startswith("env-prefix:"):
                continue
            _t = str(_e.type.value if hasattr(_e.type, "value")
                     else _e.type).lower()
            if _t in _DATASTORE_TYPES:
                _concrete_ds.setdefault(_t, set()).add(
                    (getattr(_e, "subtype", "") or "").lower())

        # Build the full env-var inventory: required + optional (these already
        # fold in AST `os.getenv`, Spring `${...}`, .env keys, regex scan).
        _all_env_vars = set(required_env_vars) | set(optional_env_vars)
        for _ev in _all_env_vars:
            _ev_up = (_ev or "").upper()
            if not _ev_up:
                continue
            for _needle, _etype, _esub in _ENV_EXT_RULES:
                if _needle in _ev_up:
                    # Dedup key: prefer subtype when known, else the
                    # category — mirrors how Step 9d / Step 5 name entries.
                    _name = (_esub or _etype.value).lower()
                    if _name in existing_ext:
                        break
                    # Suppress when a concrete same-type store already
                    # exists (unless this is a distinct named store).
                    _tn = (_etype.value if hasattr(_etype, "value")
                           else str(_etype)).lower()
                    if _tn in _concrete_ds:
                        _seen = _concrete_ds[_tn]
                        _es = (_esub or "").lower()
                        _distinct = (bool(_es) and "" not in _seen
                                     and _es not in _seen)
                        if not _distinct:
                            break
                    ext_svcs.append(ExternalService(
                        type=_etype, name=_name, version="",
                        subtype=_esub, source=f"env-prefix:{_needle}",
                    ))
                    existing_ext.add(_name)
                    break  # first matching rule wins for this env var

        # ── 9e. Existing-Dockerfile facts (authoritative when present) ─────────
        # Parse the Dockerfile content the upstream service discovery already
        # collected.  The Dockerfile is THE most authoritative source for
        # `base_image`, `exposed_ports`, and runtime `CMD`/`ENTRYPOINT`
        # whenever a repo ships one — because the operator already committed
        # to those values.  When no Dockerfile is present (the
        # IaC-from-scratch case), this step is a no-op and the framework /
        # language defaults from Step 10 take over.
        report_base_image: str = ""
        # Dockerfile path captured when Step 9e successfully parses one —
        # the Step-19 fallback used dockerfile_map which is empty on the
        # sandbox-parse path.  {service_name: rel_dockerfile_path}.
        report_dockerfile_path: str = ""
        _parsed_df_paths: dict[str, str] = {}
        if parsed_service_data:
            try:
                from backend.orchestrator.agents.code_intelligence.dockerfile_parser import (
                    parse_dockerfile, derive_runtime_command,
                )
            except Exception as _exc:
                logger.warning("[code_intelligence] dockerfile_parser import failed: %r", _exc)
                parse_dockerfile = None  # type: ignore
                derive_runtime_command = None  # type: ignore

            if parse_dockerfile is not None:
                _svc_by_name: dict[str, int] = {
                    s.name: i for i, s in enumerate(new_services)
                }
                for _svc_name, _det in parsed_service_data.items():
                    if not isinstance(_det, dict):
                        continue
                    _df_content = _det.get("dockerfile", "")
                    if not _df_content:
                        continue
                    try:
                        _df = parse_dockerfile(_df_content)
                    except Exception as _exc:
                        logger.warning(
                            "[code_intelligence] dockerfile parse failed for %s: %r",
                            _svc_name, _exc,
                        )
                        continue

                    _idx = _svc_by_name.get(_svc_name)
                    if _idx is None:
                        continue
                    _svc = new_services[_idx]
                    _updates: dict[str, Any] = {}

                    # EXPOSE — authoritative.  Prepend to existing exposed_ports
                    # so synthesizer sees the operator-chosen port first.
                    if _df.get("exposed_ports"):
                        _merged_ports = list(_df["exposed_ports"])
                        for _p in (_svc.exposed_ports or []):
                            if _p not in _merged_ports:
                                _merged_ports.append(_p)
                        _updates["exposed_ports"] = _merged_ports

                    # CMD/ENTRYPOINT — fill if not already set
                    _runtime_cmd = derive_runtime_command(_df) if derive_runtime_command else ""
                    if _runtime_cmd:
                        if not (_svc.entry_point or "").strip():
                            _updates["entry_point"] = _runtime_cmd
                        if not (_svc.start_command or "").strip():
                            _updates["start_command"] = _runtime_cmd

                    if _updates:
                        new_services[_idx] = _svc.model_copy(update=_updates)

                    # Populate the typed DockerfileFacts submodel on the
                    # service (replaces the older __dockerfile__ JSON hack).
                    from backend.shared.schemas.pipeline_state import DockerfileFacts
                    _df_facts = DockerfileFacts(
                        base_image    = _df.get("base_image", "") or "",
                        builder_image = _df.get("builder_image", "") or "",
                        is_multistage = bool(_df.get("is_multistage", False)),
                        stages        = list(_df.get("stages") or []),
                        exposed_ports = list(_df.get("exposed_ports") or []),
                        workdir       = _df.get("workdir", "") or "",
                        user          = _df.get("user", "") or "",
                        healthcheck   = _df.get("healthcheck", "") or "",
                        cmd           = _df.get("cmd", "") or "",
                        entrypoint    = _df.get("entrypoint", "") or "",
                        env           = dict(_df.get("env") or {}),
                        args          = dict(_df.get("args") or {}),
                    )
                    new_services[_idx] = new_services[_idx].model_copy(update={
                        "dockerfile_facts": _df_facts,
                    })

                    # Top-level base_image: prefer the primary service's
                    # runtime image.  We pick the first service with a
                    # detected base_image as a representative.
                    if not report_base_image and _df.get("base_image"):
                        report_base_image = _df["base_image"]

                    # Record this service's Dockerfile path.  On the
                    # sandbox-parse path `dockerfile_map` is empty, so the
                    # Step-19 fallback produced "" even though the file
                    # parsed fine.  Step 19 resolves primary preference
                    # from this map.
                    _mi = _svc_by_name.get(_svc_name)
                    if _mi is not None:
                        _sp = (new_services[_mi].path or "").strip("/")
                        _dfp = (f"{_sp}/Dockerfile" if _sp else "Dockerfile")
                        _parsed_df_paths[new_services[_mi].name] = _dfp
                        if not report_dockerfile_path:
                            report_dockerfile_path = _dfp

        # ── 9f. Cross-service edges (Phase 4: semgrep + host resolver) ─────────
        # Resolve raw semgrep findings to either:
        #   - direct edges (HTTP/gRPC) → appended to fixed_edges
        #   - messaging topology (Kafka pub/sub) → stashed for later
        # The resolver also tries to infer A→B from matching pub/sub topic
        # names, which lets the K8s synthesizer add NetworkPolicy + topic
        # provisioning even when there's no direct call.
        messaging_topology: list[dict] = []
        unresolved_edge_findings: list[dict] = []
        if isinstance(edge_facts, dict) and edge_facts.get("services"):
            try:
                from backend.orchestrator.agents.code_intelligence.edge_resolver import (
                    resolve_edge_findings,
                )
                # Build path → name mapping from the services we already know
                _services_by_path: dict[str, str] = {}
                for _s in new_services:
                    if _s.path:
                        _services_by_path[_s.path.replace("\\", "/").strip("/")] = _s.name
                    # Also map "." for root-located services so the
                    # resolver can find single-service repos.
                    if not _s.path and _s.name:
                        _services_by_path["."] = _s.name

                direct_edges, messaging_topology, unresolved_edge_findings = (
                    resolve_edge_findings(edge_facts, _services_by_path)
                )

                # De-dup against compose-derived fixed_edges by (from, to, protocol)
                _existing_keys = {
                    (e.service_from, e.service_to,
                     getattr(e, "protocol", "") or "http")
                    for e in fixed_edges
                }
                for e in direct_edges:
                    _key = (e["from"], e["to"], e["protocol"])
                    if _key in _existing_keys:
                        continue
                    try:
                        fixed_edges.append(ServiceEdge(
                            service_from=e["from"],
                            service_to=e["to"],
                            protocol=e["protocol"],
                            # Default heuristic frequency; refined later by
                            # workload-profile inference.  is_critical=True if
                            # protocol is grpc (typically backbone calls).
                            frequency_per_sec=1.0,
                            is_critical=(e["protocol"] == "grpc"),
                        ))
                        _existing_keys.add(_key)
                    except Exception as _exc:
                        logger.warning(
                            "[code_intelligence] failed to build ServiceEdge from %r: %r",
                            e, _exc,
                        )

                logger.info(
                    "[code_intelligence] resolved edges: direct=%d messaging=%d unresolved=%d",
                    len(direct_edges), len(messaging_topology),
                    len(unresolved_edge_findings),
                )
            except Exception as _exc:
                logger.warning(
                    "[code_intelligence] edge resolution failed: %r", _exc,
                )

        # ── 9f-2. Messaging topology from BROKER edges (P2) ───────────────────
        # resolve_edge_findings only yields messaging_topology from
        # semgrep code patterns, which miss polyglot brokers (otel-demo:
        # Go/.NET/Kotlin Kafka clients → 0 topics despite real
        # accounting/checkout/fraud-detection→kafka edges).  Synthesize
        # deterministically from the STRUCTURAL broker edges we already
        # have: a service connected to a queue/broker is a participant.
        # Direction (produce vs consume) is only filled when the edge
        # carries that hint; otherwise the service is an honest
        # orphan_endpoint (side unknown) — the synthesizer still gets
        # broker provisioning + NetworkPolicy from this.  Activates only
        # when a broker exists, so non-broker repos are unaffected.
        try:
            _broker_proto: dict[str, str] = {}   # broker svc name → protocol
            for _x in ext_svcs:
                _xt = str(_x.type.value if hasattr(_x.type, "value")
                          else _x.type).lower()
                if _xt == "queue":
                    _broker_proto[_x.name.lower()] = (
                        (getattr(_x, "subtype", "") or "kafka").lower())
            _PUBSUB_PROTOS = {
                "kafka", "rabbitmq", "amqp", "nats", "sqs", "sns",
                "pubsub", "eventhub", "servicebus", "pulsar", "queue",
            }

            # Harvest per-service produce/consume DIRECTION from the
            # semgrep edge findings.  These rules match polyglot Kafka
            # clients (otel-demo: checkout→publish, accounting→subscribe)
            # but the resolver discards them because the topic name is a
            # variable, not a literal.  We don't need the topic to know
            # the SIDE — use the direction to split pub/sub instead of
            # dumping every broker participant into orphan_endpoints.
            _sem_dir: dict[str, set[str]] = {}
            if isinstance(edge_facts, dict):
                _spaths = sorted(
                    ((s.path or "").replace("\\", "/").strip("/"), s.name)
                    for s in new_services if (s.path or "")
                )

                def _svc_of(_fp: str) -> str:
                    # edge_finder reports ABSOLUTE files
                    # (/repo/src/accounting/Consumer.cs) while service
                    # paths are repo-relative (src/accounting) — same
                    # mismatch route_resolver._is_registered handles.
                    # Match the service path as a path-segment-aligned
                    # substring; prefer the most specific (longest).
                    _fp = "/" + (_fp or "").replace("\\", "/").strip("/")
                    _best, _bn = "", ""
                    for _p, _n in _spaths:
                        if not _p:
                            continue
                        if (_fp.endswith("/" + _p)
                                or ("/" + _p + "/") in _fp) \
                                and len(_p) > len(_best):
                            _best, _bn = _p, _n
                    return _bn

                for _sk, _eb in (edge_facts.get("services") or {}).items():
                    if not isinstance(_eb, dict):
                        continue
                    for _f in (_eb.get("findings") or []):
                        if not isinstance(_f, dict):
                            continue
                        _fp = (_f.get("protocol") or "").lower()
                        _fd = (_f.get("direction") or "").lower()
                        if (_fp not in _PUBSUB_PROTOS
                                or _fd not in ("publish", "subscribe")):
                            continue
                        _sv = _svc_of(_f.get("file") or "")
                        if _sv:
                            _sem_dir.setdefault(_sv, set()).add(_fd)

            _existing_topics = {
                (str(t.get("topic", "")).lower(), str(t.get("protocol", "")).lower())
                for t in (messaging_topology or [])
                if isinstance(t, dict)
            }
            # broker name → {"pub":set, "sub":set, "any":set}
            _btopo: dict[tuple[str, str], dict[str, set]] = {}
            for _e in fixed_edges:
                _ef = (_e.service_from or "")
                _et = (_e.service_to or "")
                _ep = (getattr(_e, "protocol", "") or "").lower()
                _ecp = (getattr(_e, "communication_pattern", "") or "").lower()
                # Identify the broker side + protocol.
                _broker = ""
                if _et.lower() in _broker_proto:
                    _broker, _part = _et, _ef
                elif _ef.lower() in _broker_proto:
                    _broker, _part = _ef, _et
                elif _ep in _PUBSUB_PROTOS and _et:
                    _broker, _part = _et, _ef
                if not _broker or not _part:
                    continue
                _proto = (_broker_proto.get(_broker.lower())
                          or (_ep if _ep in _PUBSUB_PROTOS else "kafka"))
                if _proto == "queue":
                    _proto = "kafka"
                _key = (_broker.lower(), _proto)
                if _key in _existing_topics:
                    continue
                _slot = _btopo.setdefault(
                    _key, {"pub": set(), "sub": set(), "any": set()})
                # Prefer the semgrep-captured direction (authoritative —
                # it saw the actual produce/consume call); fall back to
                # the structural-edge keyword heuristic; else orphan.
                _pd = (_sem_dir.get(_part)
                       or _sem_dir.get(_part.lower()) or set())
                _blob = (_ep + " " + _ecp)
                if _pd:
                    if "publish" in _pd:
                        _slot["pub"].add(_part)
                    if "subscribe" in _pd:
                        _slot["sub"].add(_part)
                elif any(k in _blob for k in ("produc", "publish", "pub_", "sink", "egress")):
                    _slot["pub"].add(_part)
                elif any(k in _blob for k in ("consum", "subscrib", "sub_", "source", "ingress")):
                    _slot["sub"].add(_part)
                else:
                    _slot["any"].add(_part)

            def _mk_eps(names):
                return [{"service": n, "file": "", "line": 0}
                        for n in sorted(names)]

            for (_brk, _proto), _slot in _btopo.items():
                # A participant seen on a specific side shouldn't also be
                # double-listed as orphan.
                _known = _slot["pub"] | _slot["sub"]
                _orph = _slot["any"] - _known
                if not (_slot["pub"] or _slot["sub"] or _orph):
                    continue
                messaging_topology.append({
                    "topic":            _brk,   # broker-level (no topic name from structural edges)
                    "protocol":         _proto,
                    "publishers":       _mk_eps(_slot["pub"]),
                    "subscribers":      _mk_eps(_slot["sub"]),
                    "orphan_endpoints": _mk_eps(_orph),
                })
            if _btopo:
                logger.info(
                    "[code_intelligence] messaging fallback: +%d broker topic(s) "
                    "(%s)", len(_btopo),
                    ", ".join(f"{b}:{p}" for b, p in _btopo),
                )
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] messaging fallback failed: %r", _exc,
            )

        # ── Shape E topic merge into messaging_topology ────────────────────
        # Shape E (sandbox SCIP topic_constants) collected pub/sub topic
        # records earlier — merge them in now that messaging_topology is
        # finalised by the structural/broker fallback above.  Dedup against
        # any topic name already present (the structural path may have
        # produced a broker-level entry that matches).
        try:
            _existing_topics = {
                (t.get("topic", ""), t.get("protocol", ""))
                for t in (messaging_topology or [])
                if isinstance(t, dict)
            }
            _e_added = 0
            for _entry in (_shape_e_topics_for_messaging or []):
                _k = (_entry.get("topic", ""), _entry.get("protocol", ""))
                if _k in _existing_topics:
                    continue
                _existing_topics.add(_k)
                messaging_topology.append(_entry)
                _e_added += 1
            if _e_added:
                logger.info(
                    "[code_intelligence] Shape E messaging_topology: +%d "
                    "pubsub topic(s) from SCIP topic_constants",
                    _e_added,
                )
        except NameError:
            # _shape_e_topics_for_messaging wasn't initialised — Shape E
            # exception path already logged.
            pass
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] Shape E topic merge failed: %r", _exc,
            )

        # ── 9g. Route extraction (Phase 6A: real Ingress + probe paths) ───────
        # Resolve raw route_finder findings into a per-service route table,
        # an Ingress path prefix, and a health endpoint.  This is the
        # authoritative source for those over the topology-derived guesses.
        report_route_table: list[RouteInfo] = []
        _route_by_name: dict[str, dict] = {}   # service_name → resolved blob
        _route_health_hint: str | None = None
        if isinstance(route_facts, dict) and route_facts.get("services"):
            try:
                from backend.orchestrator.agents.code_intelligence.route_resolver import (
                    resolve_routes,
                )
                _rr = resolve_routes(route_facts, scip_facts or {})
                # route_facts is keyed by service PATH (paths_to_scan);
                # map back to service name like Step 9f does.
                _path_to_name: dict[str, str] = {}
                for _s in new_services:
                    _pp = (_s.path or "").replace("\\", "/").strip("/")
                    _path_to_name[_pp] = _s.name
                    if not _s.path:
                        _path_to_name["."] = _s.name
                # Canonicalize the repo-ROOT scan key.  route_facts keys a
                # root-located service "."; that service may carry path
                # "."/"" (or, if discovery mis-stored it, its name) so the
                # bare "." would otherwise orphan its routes.  Resolve the
                # root service deterministically: the one whose path is
                # ""/".", else the single service NOT matched by any
                # subdir scan key.  Alias both "" and "." to it so its
                # routes attribute to the real name (e.g. "proshop"), and
                # ingress/health/SPA→API all agree.
                _root_name = next(
                    (s.name for s in new_services
                     if (s.path or "").replace("\\", "/").strip("/")
                     in ("", ".")),
                    None,
                )
                if _root_name is None:
                    _scan_keys = {
                        (k or "").strip("/")
                        for k in (_rr.get("by_service") or {})
                    }
                    _unclaimed = [
                        s.name for s in new_services
                        if (s.path or "").replace("\\", "/").strip("/")
                        not in _scan_keys
                    ]
                    if len(_unclaimed) == 1:
                        _root_name = _unclaimed[0]
                if _root_name:
                    _path_to_name.setdefault(".", _root_name)
                    _path_to_name.setdefault("", _root_name)
                # A PURE client-side SPA (CRA React / Vue / Angular /
                # Svelte / Preact / Solid / Gatsby / Vite) exposes no
                # server endpoints — semgrep's "routes" there are
                # React-Router-style `<Route path=…>` client declarations,
                # not deployable HTTP routes.  Skip them so they don't
                # pollute the route table / health / ingress.  SSR meta-
                # frameworks (Next.js, Nuxt, SvelteKit, Remix, Astro) DO
                # serve routes and are deliberately NOT skipped.
                _PURE_SPA = ("react", "vue", "angular", "svelte", "preact",
                             "solid", "ember", "gatsby", "vite",
                             "create-react-app", "backbone", "alpine")
                _SSR_KEEP = ("next", "nuxt", "sveltekit", "remix", "astro",
                             "express", "koa", "fastify", "hapi", "nest")
                _pure_spa_names = {
                    s.name for s in new_services
                    if (lambda fw: any(t in fw for t in _PURE_SPA)
                        and not any(t in fw for t in _SSR_KEEP))
                       ((s.framework or "").lower())
                }
                # Repo-relative paths of those SPAs.  The repo-root scan ('.')
                # walks the WHOLE tree, so an `axios.get('/api/…')` inside
                # frontend/src/ gets picked up and (wrongly) attributed to the
                # root backend service.  A "route" whose file lives under an
                # SPA path is a client-side CALL, not a server registration —
                # drop it below.
                _spa_paths = tuple(
                    _p for s in new_services if s.name in _pure_spa_names
                    for _p in [(s.path or "").replace("\\", "/").strip("/")]
                    if _p and _p != "."
                )
                for _svc_key, _blob in (_rr.get("by_service") or {}).items():
                    _norm = _svc_key.strip("/") if _svc_key != "." else "."
                    _sname = (_path_to_name.get(_norm)
                              or _path_to_name.get(_svc_key)
                              or (new_services[0].name
                                  if len(new_services) == 1 else _svc_key))
                    if _sname in _pure_spa_names:
                        logger.info(
                            "[code_intelligence] skipped %d client-side "
                            "route(s) for SPA frontend %r (not server "
                            "endpoints)", len(_blob.get("routes") or []),
                            _sname,
                        )
                        continue
                    _kept = []
                    for _r in (_blob.get("routes") or []):
                        # A route file under a pure-SPA path is a client-side
                        # axios/fetch call, not a server route — drop it.
                        _rrel = (_r.get("file") or "").replace("\\", "/")
                        _rrel = _rrel.split("/repo/", 1)[-1].lstrip("/")
                        if any(_rrel == _sp or _rrel.startswith(_sp + "/")
                               for _sp in _spa_paths):
                            continue
                        _kept.append(_r)
                        report_route_table.append(RouteInfo(
                            service_name=_sname,
                            method=_r.get("method") or "any",
                            path=_r.get("path") or "/",
                            file=_r.get("file") or "",
                            line=_r.get("line") or 0,
                            is_health=bool(_r.get("is_health")),
                            registered=bool(_r.get("registered", True)),
                        ))
                    if len(_kept) != len(_blob.get("routes") or []):
                        _blob = {**_blob, "routes": _kept}
                    _route_by_name[_sname] = _blob
                # Pick a global health hint: prefer the primary web/app
                # service's health path, else any service's.
                for _s in new_services:
                    _b = _route_by_name.get(_s.name)
                    if _b and _b.get("health_path"):
                        _route_health_hint = _b["health_path"]
                        break
                if not _route_health_hint:
                    for _b in _route_by_name.values():
                        if _b.get("health_path"):
                            _route_health_hint = _b["health_path"]
                            break
                logger.info(
                    "[code_intelligence] routes: services=%d total=%d health=%r",
                    len(_route_by_name), len(report_route_table),
                    _route_health_hint,
                )
            except Exception as _exc:
                logger.warning(
                    "[code_intelligence] route resolution failed: %r", _exc,
                )

        # ── 10. Exposed ports (framework-default → language-default fallback) ─
        # Framework-default ports are MUCH more accurate than the generic
        # language fallback below.  e.g. FastAPI's actual default is 8000,
        # not 8080; Vite is 5173, not 3000; Echo is 1323, etc.
        _FRAMEWORK_PORT: dict[str, int] = {
            # Python web frameworks
            "FastAPI": 8000, "Flask": 5000, "Django": 8000, "Quart": 5000,
            "Sanic": 8000, "Starlette": 8000, "Bottle": 8080, "Tornado": 8888,
            "Falcon": 8000,
            # Node web frameworks.  Express/Koa/Fastify/Hapi have NO
            # built-in port (the app picks one, conventionally via
            # process.env.PORT) — the de-facto MERN/tutorial default is
            # 5000, which also keeps a backend off the frontend dev
            # ports (React 3000, Vite 5173) it's usually co-located with.
            "Express": 5000, "Fastify": 5000, "Koa": 5000, "Hapi": 5000,
            "NestJS": 3000, "Next.js": 3000,
            # Frontend dev / build servers
            "Vite": 5173, "React": 3000, "Nuxt.js": 3000,
            # JVM frameworks
            "Spring Boot": 8080, "Spring": 8080, "Quarkus": 8080,
            "Micronaut": 8080, "Vert.x": 8080, "Dropwizard": 8080,
            "Play": 9000, "JAX-RS": 8080,
            # Go frameworks
            "Gin": 8080, "Echo": 1323, "Fiber": 3000, "Chi": 8080,
            "Gorilla Mux": 8080, "Iris": 8080,
        }
        _DEFAULT_PORT: dict[str, int] = {
            "Go": 8080, "Python": 8080, "TypeScript": 3000, "JavaScript": 3000,
            "Java": 8080, "Kotlin": 8080, "C#": 8080, "Rust": 8080,
            "PHP": 80, "Ruby": 3000, "Elixir": 4000,
        }
        # Ports already claimed by REAL (detected) configs are
        # authoritative and reserved; backfilled defaults must not
        # collide with them or with each other (two services on one
        # port → invalid Service/Ingress).
        _used_ports: set[int] = set()
        for svc in new_services:
            for p in (svc.exposed_ports or []):
                _used_ports.add(int(p))

        _backfilled: list[ServiceInfo] = []
        for svc in new_services:
            if not svc.exposed_ports:
                # Prefer framework default — most accurate signal for "what
                # port would this app bind to if launched with no flags".
                fw = (svc.framework or "").strip()
                port = _FRAMEWORK_PORT.get(fw)
                if port is None:
                    port = _DEFAULT_PORT.get(svc.language or "")
                if port is not None:
                    # Deterministic de-collision: if the default is taken
                    # (by a real port or an earlier backfill), step up to
                    # the next free port so co-located services (e.g. a
                    # MERN backend + React frontend) stay distinct.
                    _p = int(port)
                    while _p in _used_ports and _p < 65535:
                        _p += 1
                    _used_ports.add(_p)
                    svc = svc.model_copy(update={"exposed_ports": [_p]})
            _backfilled.append(svc)
        new_services = _backfilled

        _seen_p: set[int] = set()
        _all_p: list[int] = []
        for svc in new_services:
            for p in (svc.exposed_ports or []):
                if p not in _seen_p:
                    _seen_p.add(p)
                    _all_p.append(p)
        exposed_ports = sorted(_all_p)

        # ── 11. Workload profiles ──────────────────────────────────────────────
        _in_deg:  dict[str, int]   = {s.name: 0   for s in new_services}
        _out_deg: dict[str, int]   = {s.name: 0   for s in new_services}
        _crit_in: dict[str, int]   = {s.name: 0   for s in new_services}
        _qps_in:  dict[str, float] = {s.name: 0.0 for s in new_services}
        for e in fixed_edges:
            if e.service_to in _in_deg:
                _in_deg[e.service_to]  += 1
                _qps_in[e.service_to]  += e.frequency_per_sec
                if e.is_critical:
                    _crit_in[e.service_to] += 1
            if e.service_from in _out_deg:
                _out_deg[e.service_from] += 1

        _MEM_KW  = {"redis", "valkey", "memcach", "cache", "session", "store", "-db",
                    "database", "postgres", "mysql", "mongo", "sqlite"}
        _IO_KW   = {"kafka", "queue", "broker", "stream", "collect", "export",
                    "monitor", "trace", "search", "elastic", "metric", "log",
                    "sink", "forwarder", "relay", "proxy", "gateway"}
        _CPU_KW  = {"worker", "processor", "compute", "inference", "llm", "ml",
                    "ai", "crunch", "compress", "encrypt", "render", "transform",
                    "batch", "job", "task", "pipeline"}
        _LANG_IO  = {"Python", "JavaScript", "TypeScript", "Ruby", "PHP", "Elixir"}
        _LANG_CPU = {"Go", "Rust", "C++", "Java", "Kotlin", "C#"}

        workload_profiles: list[ServiceWorkloadProfile] = []
        # Kinds that are NOT long-running request servers — the QPS / replica
        # heuristic below makes no sense for them.  A dbt batch_job has zero
        # steady-state QPS (it's invoked, runs once, exits); a CRON_JOB / FaaS
        # has whatever frequency the schedule dictates, but always scales to
        # zero between invocations.  For these, replicas=1 and the qps_in
        # graph signal stays untouched (it's already 0 for these kinds since
        # they have no inbound edges) but we explicitly stamp it to 0 to
        # short-circuit the `max(_qps, 5.0)` baseline that exists to avoid
        # divide-by-zero on services with no detected traffic.
        _NON_SERVICE_KINDS = {
            ServiceKind.BATCH_JOB, ServiceKind.CRON_JOB,
            ServiceKind.FUNCTION,  ServiceKind.WORKER,
        }
        for svc in new_services:
            _nl   = svc.name.lower()
            _lang = svc.language or ""
            _kind = getattr(svc, "kind", ServiceKind.SERVICE)
            if   any(_w in _nl for _w in _MEM_KW):  _wtype = WorkloadType.MEMORY_BOUND
            elif any(_w in _nl for _w in _IO_KW):   _wtype = WorkloadType.IO_BOUND
            elif any(_w in _nl for _w in _CPU_KW):  _wtype = WorkloadType.CPU_BOUND
            elif _lang in _LANG_CPU:                 _wtype = WorkloadType.CPU_BOUND
            elif _lang in _LANG_IO:                  _wtype = WorkloadType.IO_BOUND
            else:                                    _wtype = WorkloadType.BALANCED
            # batch_job / cron_job / function / worker are CPU-bound by
            # default — they exist to *do work*, not to fan-out network I/O.
            if _kind in _NON_SERVICE_KINDS and _wtype == WorkloadType.BALANCED:
                _wtype = WorkloadType.CPU_BOUND

            _ind        = _in_deg.get(svc.name, 0)
            _outd       = _out_deg.get(svc.name, 0)
            _crit       = _crit_in.get(svc.name, 0)
            _qps        = _qps_in.get(svc.name, 0.0)
            _crit_score = round(_crit / max(_ind, 1), 2)

            if _kind in _NON_SERVICE_KINDS:
                # Triggered workloads: no QPS, single replica (cron/batch run
                # one task at a time; FaaS scales horizontally per invocation,
                # not via replica count).  CPU/mem follow the workload-type
                # picks below — batch transforms generally need more memory
                # than the API-server default.
                _qps_out = 0.0
                _replicas = 1
                _bottleneck = False
                _hot_path = False
                _notes = (
                    f"non-service workload (kind={_kind.value}) — "
                    "scales to zero between invocations, no steady-state QPS"
                )
            else:
                _qps_out = max(_qps, 5.0)
                _replicas = 3 if _qps >= 50 else 2 if _qps >= 15 else 1
                _bottleneck = _ind >= 5
                _hot_path = _crit_score >= 0.5
                _notes = ""

            if   _wtype == WorkloadType.MEMORY_BOUND:
                _cpu, _mem = "0.25", "512Mi"
            elif _wtype == WorkloadType.CPU_BOUND or _lang in ("Java", "Kotlin", "C#"):
                _cpu, _mem = "0.5",  "512Mi"
            else:
                _cpu, _mem = "0.25", "256Mi"
            if _replicas >= 3:
                _cpu, _mem = "0.5", "512Mi"
            workload_profiles.append(ServiceWorkloadProfile(
                service_name=svc.name, workload_type=_wtype,
                estimated_qps=_qps_out,
                in_degree=_ind, out_degree=_outd,
                criticality_score=_crit_score,
                is_bottleneck=_bottleneck, is_hot_path=_hot_path,
                recommended_replicas=_replicas, recommended_cpu=_cpu,
                recommended_memory=_mem, notes=_notes,
            ))

        # ── 12. Storage specs from external services ───────────────────────────
        _EXT_STORAGE: dict[str, tuple] = {
            "database":   ("/var/lib/postgresql/data",  "20Gi", "premium",  "ReadWriteOnce"),
            "cache":      ("/data",                      "5Gi",  "standard", "ReadWriteOnce"),
            "queue":      ("/var/lib/data",              "20Gi", "standard", "ReadWriteOnce"),
            "search":     ("/usr/share/opensearch/data", "30Gi", "standard", "ReadWriteOnce"),
            "monitoring": ("/prometheus",                "10Gi", "standard", "ReadWriteOnce"),
            "tracing":    ("/badger",                    "10Gi", "standard", "ReadWriteOnce"),
            "storage":    ("/data",                      "50Gi", "standard", "ReadWriteMany"),
        }
        _SERVICE_STORAGE_PATHS = {
            "grafana":    "/var/lib/grafana",
            "prometheus": "/prometheus",
            "opensearch": "/usr/share/opensearch/data",
            "jaeger":     "/badger",
        }
        # Engine/subtype → the data directory of that engine's official
        # container image.  The broad `type` (database/cache/…) is too
        # coarse — every DB would otherwise inherit Postgres's data dir.
        # `subtype` is captured at detection, so use it as the most
        # specific signal for the mount path.
        _ENGINE_STORAGE: dict[str, str] = {
            "postgres": "/var/lib/postgresql/data",
            "postgresql": "/var/lib/postgresql/data",
            "mysql": "/var/lib/mysql",
            "mariadb": "/var/lib/mysql",
            "mongodb": "/data/db", "mongo": "/data/db",
            "redis": "/data", "valkey": "/data",
            "elasticsearch": "/usr/share/elasticsearch/data",
            "opensearch": "/usr/share/opensearch/data",
            "cassandra": "/var/lib/cassandra",
            "clickhouse": "/var/lib/clickhouse",
            "cockroachdb": "/cockroach/cockroach-data",
            "cockroach": "/cockroach/cockroach-data",
            "mssql": "/var/opt/mssql", "sqlserver": "/var/opt/mssql",
            "influxdb": "/var/lib/influxdb2", "neo4j": "/data",
            "rabbitmq": "/var/lib/rabbitmq", "kafka": "/var/lib/kafka/data",
            "minio": "/data", "etcd": "/etcd-data",
        }
        storage_specs: list[StorageSpec] = []
        existing_storage: set[str] = set()
        for ext in ext_svcs:
            if ext.name in existing_storage:
                continue
            _stype = str(ext.type.value if hasattr(ext.type, "value") else ext.type).lower()
            _esrc = (getattr(ext, "source", "") or "")
            # A service known ONLY from an env-var prefix (a DSN /
            # connection string / API key) is reached over the network —
            # the repo never self-hosts it. That covers SaaS observability
            # (Sentry/Datadog) AND a managed/online datastore like MongoDB
            # Atlas behind MONGO_URI. Either way it must never get a PVC:
            # there is no in-cluster workload to mount it, and a managed
            # datastore manages its own storage.
            if _esrc.startswith("env-prefix:"):
                continue
            if _stype in _EXT_STORAGE:
                _mp, _sz, _sc, _am = _EXT_STORAGE[_stype]
                # Path precedence: engine/subtype (most specific) →
                # service name → broad type default.
                _eng = (getattr(ext, "subtype", "") or "").lower()
                _mp = (_ENGINE_STORAGE.get(_eng)
                       or _SERVICE_STORAGE_PATHS.get(ext.name.lower())
                       or _ENGINE_STORAGE.get(ext.name.lower())
                       or _mp)
                storage_specs.append(StorageSpec(
                    service_name=ext.name, mount_path=_mp, size=_sz,
                    storage_class=_sc, access_mode=_am,
                    retention_on_delete=(_stype == "database"),
                ))
                existing_storage.add(ext.name)

        # ── 12b. Code/config-derived storage (Phase 6C Tier 1) ────────────────
        # The external-service loop only covers managed datastores we
        # inferred (postgres, redis…).  Apps ALSO persist state directly:
        # an embedded sqlite file, an UPLOAD_DIR, a chromadb path.  Mine
        # those from already-collected config values + dependency
        # corroboration — host-side, no sandbox rebuild.  Dedupe against
        # the inferred specs by (service, mount_path).
        try:
            from backend.orchestrator.agents.code_intelligence.storage_resolver import (
                resolve_storage,
            )
            _stor_p2n: dict[str, str] = {}
            for _s in new_services:
                _pp = (_s.path or "").replace("\\", "/").strip("/")
                _stor_p2n[_pp] = _s.name
                if not _s.path:
                    _stor_p2n["."] = _s.name
            _default_svc = (new_services[0].name if len(new_services) == 1
                            else (new_services[0].name if new_services else "app"))
            _existing_mp = {(s.service_name, s.mount_path) for s in storage_specs}
            for _cs in resolve_storage(
                config_facts, dependencies, _stor_p2n, _default_svc,
                storage_facts=storage_facts,
            ):
                _k = (_cs["service_name"], _cs["mount_path"])
                if _k in _existing_mp:
                    continue
                _existing_mp.add(_k)
                storage_specs.append(StorageSpec(
                    service_name=_cs["service_name"],
                    mount_path=_cs["mount_path"],
                    size=_cs["size"],
                    storage_class=_cs["storage_class"],
                    access_mode=_cs["access_mode"],
                    retention_on_delete=_cs["retention_on_delete"],
                ))
                logger.info(
                    "[code_intelligence] storage: %s %s (%s, %s)",
                    _cs["service_name"], _cs["mount_path"],
                    _cs["kind"], _cs["source"],
                )
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] storage resolution failed: %r", _exc,
            )

        # Container mount-path list (ArchitectureReport.volume_mounts):
        # the distinct paths every PVC/volume must back.
        volume_mounts = sorted({s.mount_path for s in storage_specs if s.mount_path})

        # ── 13. Ingress routes ─────────────────────────────────────────────────
        _proxy_names = {
            s.name for s in new_services
            if any(h in s.name.lower() for h in {"proxy", "gateway", "router", "ingress", "lb", "edge"})
        }
        _svc_port_map: dict[str, int] = {
            s.name: (s.exposed_ports[0] if s.exposed_ports else 8080)
            for s in new_services
        }
        ingress_routes: list[IngressRoute] = []
        existing_route_svcs: set[str] = set()
        _primary_proxy = next(iter(sorted(_proxy_names)), "")
        if _primary_proxy:
            ingress_routes.append(IngressRoute(
                path="/", service_name=_primary_proxy,
                service_port=_svc_port_map.get(_primary_proxy, 8080),
                protocols=["http", "https"], tls_enabled=False, auth_required=False,
            ))
            existing_route_svcs.add(_primary_proxy)

        _web_langs = {"TypeScript", "JavaScript", "PHP", "Ruby", "Python", "Elixir"}
        _proxy_targets = [e.service_to for e in fixed_edges if e.service_from in _proxy_names]
        _web_targets   = [
            t for t in _proxy_targets
            if any(s.name == t and s.language in _web_langs for s in new_services)
        ]
        _main_frontend: str | None = None
        if _web_targets:
            _out_counts    = {n: _out_deg.get(n, 0) for n in set(_web_targets)}
            _main_frontend = max(_out_counts, key=lambda k: _out_counts[k])

        for edge in fixed_edges:
            if edge.service_from not in _proxy_names:
                continue
            _target = edge.service_to
            if _target in existing_route_svcs:
                continue
            _port      = _svc_port_map.get(_target, 8080)
            _target_lc = _target.lower()
            _ui_route  = any(tok in _target_lc for tok in ("jaeger", "grafana", "prometheus", "flagd-ui", "docs"))
            _proto     = (["http", "https"] if _ui_route else
                          (["grpc"] if edge.protocol in ("grpc", "rpc") else ["http", "https"]))
            _path      = "/" if _target == _main_frontend else f"/{_target}"
            if _path == "/" and _primary_proxy:
                _path  = f"/{_target}"
            ingress_routes.append(IngressRoute(
                path=_path, service_name=_target, service_port=_port,
                protocols=_proto, tls_enabled=False, auth_required=False,
            ))
            existing_route_svcs.add(_target)

        # ── 13b. Ingress from REAL routes (authoritative over topology) ───────
        # When Phase-6A found actual route declarations, the per-service
        # path prefix is the truth — replace the edge-graph guesses.  Keep
        # the topology fallback only when no routes were detected at all.
        if _route_by_name:
            # The API mount is frequently a settings constant
            # (`app.include_router(api, prefix=settings.API_V1_STR)`)
            # that semgrep cannot resolve to a literal, so a multi-router
            # service legitimately collapses to "/".  Recover the real
            # prefix from the captured config value of a conventional
            # API-base var when one exists.
            _API_PREFIX_KEYS = (
                "API_V1_STR", "API_PREFIX", "API_BASE_PATH", "API_ROOT_PATH",
                "API_ROOT", "ROOT_PATH", "BASE_PATH",
            )
            _api_prefix = ""
            for _scfg in ((config_facts or {}).get("services") or {}).values():
                if not isinstance(_scfg, dict):
                    continue
                _vals = dict(_scfg.get("env_examples") or {})
                for _ref in (_scfg.get("env_refs") or []):
                    _rn = (_ref or {}).get("name")
                    if _rn and _rn not in _vals:
                        _vals[_rn] = _ref.get("default")
                for _kk in _API_PREFIX_KEYS:
                    _vv = _vals.get(_kk)
                    if isinstance(_vv, str) and _vv.startswith("/") and len(_vv) > 1:
                        _api_prefix = "/" + _vv.strip("/")
                        break
                if _api_prefix:
                    break

            # Route-bearing services (the APIs).  A prefix that collapsed
            # to "/" is the unresolvable-settings-constant case above.
            _api_entries: list[tuple[str, str]] = []
            for _s in new_services:
                _b = _route_by_name.get(_s.name)
                if not _b:
                    continue
                if not any(r.get("registered", True)
                           for r in (_b.get("routes") or [])):
                    continue
                _api_entries.append((_s.name, _b.get("prefix") or "/"))

            # SPA / static frontends declare NO server routes, so the loop
            # above skips them — yet they MUST own "/" to serve the UI
            # (client-side router).  Detect web-language, non-proxy,
            # non-datastore services with no detected route blob.
            _api_names = {n for n, _ in _api_entries}
            _DATASTORE_LC = ("postgres", "mysql", "redis", "mongo", "rabbit",
                              "kafka", "elastic", "db", "cache", "queue")
            _spa_names: list[str] = []
            for _s in new_services:
                if _s.name in _api_names or _s.name in _proxy_names:
                    continue
                if _route_by_name.get(_s.name):
                    continue
                if (_s.language or "") not in _web_langs:
                    continue
                if any(t in _s.name.lower() for t in _DATASTORE_LC):
                    continue
                _spa_names.append(_s.name)
            _have_spa = bool(_spa_names)

            _real_ingress: list[IngressRoute] = []
            for _name, _pfx in _api_entries:
                # Backend at "/" while an SPA also needs "/" would shadow
                # the UI: give the API its recovered prefix, else a
                # conventional /api (prefix-matches /api/v1/* too).
                if _pfx == "/":
                    _pfx = _api_prefix or ("/api" if _have_spa else "/")
                _real_ingress.append(IngressRoute(
                    path=_pfx, service_name=_name,
                    service_port=_svc_port_map.get(_name, 8080),
                    protocols=["http", "https"],
                    tls_enabled=False, auth_required=False,
                ))
            for _name in _spa_names:
                _real_ingress.append(IngressRoute(
                    path="/", service_name=_name,
                    service_port=_svc_port_map.get(_name, 3000),
                    protocols=["http", "https"],
                    tls_enabled=False, auth_required=False,
                ))
            if _real_ingress:
                ingress_routes = _real_ingress

        # ── 13c. Public-surface normalization (P3) ────────────────────────────
        # The route/topology heuristics above suit a small app (frontend
        # + API), but a service mesh has ONE public entry: its reverse
        # proxy / API gateway.  Envoy/nginx/Traefik/Kong terminates
        # ingress and routes to every backend internally, so emitting a
        # per-service Ingress for 10+ internal (often gRPC) services is
        # wrong.  Evidence of "this is THE public entry": a proxy/gateway
        # role service that ALSO fans out to other services (a real
        # reverse proxy has many downstream targets).  When present it
        # owns "/" and is the sole Ingress; everything else is private
        # mesh traffic.  No proxy (small app) → leave the
        # frontend/API result untouched (FastAPI unaffected).
        _PROXY_TOK = ("proxy", "gateway", "envoy", "nginx", "traefik",
                      "haproxy", "kong", "apisix", "ingress", "edge-router")
        _proxy_cands = [
            s.name for s in new_services
            if any(tok in s.name.lower() for tok in _PROXY_TOK)
        ]
        if _proxy_cands:
            # Prefer the proxy that actually fans out (real reverse
            # proxy); tie-break deterministically by name.
            _fanout = {
                n: sum(1 for e in fixed_edges if e.service_from == n)
                for n in _proxy_cands
            }
            _entry = max(sorted(_proxy_cands),
                         key=lambda n: _fanout.get(n, 0))
            # Only collapse if it's a believable entry: it fans out, OR
            # it's the only public-ish HTTP candidate.  A lone "router"
            # microservice with zero downstreams shouldn't hijack "/".
            if _fanout.get(_entry, 0) >= 1 or len(new_services) <= 3 \
                    or len(_proxy_cands) == 1:
                ingress_routes = [IngressRoute(
                    path="/", service_name=_entry,
                    service_port=_svc_port_map.get(_entry, 8080),
                    protocols=["http", "https"],
                    tls_enabled=False, auth_required=False,
                )]
                logger.info(
                    "[code_intelligence] ingress collapsed to proxy "
                    "entry: %s (fanout=%d, %d services)",
                    _entry, _fanout.get(_entry, 0), len(new_services),
                )
        if not _proxy_cands and len(ingress_routes) > 1:
            # No proxy: never emit conflicting "/" routes — keep the
            # first owner of "/" and all distinct non-"/" prefixes.
            _seen_paths: set[str] = set()
            _dedup: list[IngressRoute] = []
            for _r in ingress_routes:
                if _r.path in _seen_paths:
                    continue
                _seen_paths.add(_r.path)
                _dedup.append(_r)
            ingress_routes = _dedup

        # ── 14. Health endpoint ────────────────────────────────────────────────
        health_endpoint: str | None = None
        if parsed_service_data:
            _hc_paths: list[str] = []
            for det in parsed_service_data.values():
                hc_line = det.get("healthcheck_line", "")
                if not hc_line:
                    continue
                hc_m = re.search(r'https?://[^/\s]+(/[^\s"\']*)', hc_line)
                if hc_m:
                    _hc_paths.append(hc_m.group(1))
            if _hc_paths:
                health_endpoint = max(set(_hc_paths), key=_hc_paths.count)
        # Priority after an explicit Dockerfile/compose HEALTHCHECK:
        #   1. a REAL health route detected in code (Phase 6A)
        #   2. Spring actuator hint from config (Phase 3)
        #   3. generic /health default
        if not health_endpoint and _route_health_hint:
            health_endpoint = _route_health_hint
        if not health_endpoint and _config_health_hint:
            health_endpoint = _config_health_hint
        # Was a REAL health endpoint detected (Dockerfile HEALTHCHECK,
        # an actual code route, or a Spring actuator)?  If not, leave
        # `health_endpoint` EMPTY — do not fabricate "/health" (a phantom
        # path that isn't in the route table).  `health_port` below still
        # resolves, so downstream can TCP-probe the service instead.
        _health_is_real = bool(health_endpoint)
        if not health_endpoint:
            health_endpoint = ""

        # Health port = the exposed port of the service that actually
        # serves `health_endpoint` (its resolved route table contains
        # that path / picked it as its health_path).  Ports are already
        # framework-backfilled by Step 10, so this resolves the real
        # number (e.g. backend FastAPI → 8000) instead of the schema
        # sentinel 0 ("same as first exposed port", which for a
        # backend+frontend repo would wrongly mean the frontend port).
        health_port = 0
        for _hs in new_services:
            _hb = _route_by_name.get(_hs.name)
            if not _hb:
                continue
            _hpaths = {r.get("path") for r in (_hb.get("routes") or [])}
            if health_endpoint in _hpaths or _hb.get("health_path") == health_endpoint:
                if _hs.exposed_ports:
                    health_port = _hs.exposed_ports[0]
                break

        # Fallback `/health` (no real route): the loop above won't match,
        # so health_port stays 0.  Still point it at the primary backend
        # (route-richest service, else first non-SPA service with a port)
        # so a downstream TCP probe targets the right service:port.
        if health_port == 0 and not _health_is_real:
            _SPA_FW = ("react", "vue", "angular", "svelte", "preact",
                       "solid", "ember", "gatsby", "vite",
                       "create-react-app")
            _ranked = sorted(
                (s for s in new_services if s.exposed_ports),
                key=lambda s: -sum(
                    1 for r in (_route_by_name.get(s.name, {}).get("routes") or [])
                    if r.get("registered", True)
                ),
            )
            for _s in _ranked:
                _fw = (_s.framework or "").lower()
                if any(t in _fw for t in _SPA_FW):
                    continue  # skip pure-SPA frontends
                health_port = _s.exposed_ports[0]
                break
            if health_port == 0 and _ranked:   # only SPA(s) present
                health_port = _ranked[0].exposed_ports[0]

        # ── 15. API gateway detection ──────────────────────────────────────────
        _PROXY_NAME_HINTS = {"proxy", "gateway", "router", "ingress", "edge", "lb"}
        _GW_KEYWORDS: list[tuple[str, str]] = [
            ("envoy", "envoy"), ("traefik", "traefik"), ("kong", "kong"),
            ("istio", "istio"), ("nginx", "nginx"),
        ]
        api_gateway_type    = ""
        for svc in new_services:
            _name_lc  = svc.name.lower()
            _is_proxy = any(h in _name_lc for h in _PROXY_NAME_HINTS)
            _haystack = f"{_name_lc} {svc.entry_point} {svc.start_command}".lower()
            if _is_proxy and parsed_service_data and svc.name in parsed_service_data:
                _haystack += " " + parsed_service_data[svc.name].get("dockerfile", "").lower()
            for _kw, _gw in _GW_KEYWORDS:
                if _kw in _name_lc or (_is_proxy and _kw in _haystack):
                    api_gateway_type    = _gw
                    break
            if api_gateway_type:
                break

        # ── 16. Node affinity specs ────────────────────────────────────────────
        _POOL_BY_WORKLOAD: dict[str, str] = {
            "cpu_bound": "compute-optimized", "memory_bound": "memory-optimized",
            "io_bound": "general", "balanced": "general",
        }
        node_affinity_specs: list[NodeAffinitySpec] = []
        for prof in workload_profiles:
            _wtype_str = str(
                prof.workload_type.value if hasattr(prof.workload_type, "value")
                else prof.workload_type
            ).lower()
            node_affinity_specs.append(NodeAffinitySpec(
                service_name=prof.service_name,
                node_pool=_POOL_BY_WORKLOAD.get(_wtype_str, "general"),
                zone_spread=prof.recommended_replicas >= 2,
                data_locality=_wtype_str == "memory_bound",
                gpu_required="llm" in prof.service_name.lower(),
            ))

        # ── 17. CI/CD ──────────────────────────────────────────────────────────
        ci_cd_platform    = (cicd_data or {}).get("platform", "")
        ci_cd_config_path = (cicd_data or {}).get("config_path", "")
        deployment_target = (cicd_data or {}).get("deployment_target", "")
        if not deployment_target and has_dockerfile:
            deployment_target = "container"

        # ── 18. Root-level entry/build info ────────────────────────────────────
        _primary_svc     = next((s for s in new_services if s.language), None)
        entry_point      = _primary_svc.entry_point      if _primary_svc else ""
        start_command    = _primary_svc.start_command    if _primary_svc else ""
        build_command    = _primary_svc.build_command    if _primary_svc else ""
        build_output_dir = _primary_svc.build_output_dir if _primary_svc else ""

        # ── 19. HPA / dockerfile_path ─────────────────────────────────────────
        enable_hpa      = any(p.recommended_replicas >= 2 for p in workload_profiles)
        # Surface the primary service's Dockerfile path even in multi-service
        # repos — synthesizers need a concrete anchor to compare generated
        # output against.  Previously this only populated for single-service
        # repos which left the field empty for everything else.
        # Precedence: explicit dockerfile_map for the primary svc → the
        # primary svc's Step-9e-parsed path → any parsed path → any map
        # entry → "".
        if _primary_svc and _primary_svc.name in dockerfile_map:
            dockerfile_path = dockerfile_map[_primary_svc.name]
        elif _primary_svc and _primary_svc.name in _parsed_df_paths:
            dockerfile_path = _parsed_df_paths[_primary_svc.name]
        elif report_dockerfile_path:
            dockerfile_path = report_dockerfile_path
        else:
            dockerfile_path = next(iter(dockerfile_map.values()), "")

        # Convert messaging topology + unresolved findings into the typed
        # top-level report fields.  These used to live in a stringified
        # JSON blob on the primary service's `dependencies` dict; now
        # they're first-class report fields with proper Pydantic types.
        from backend.shared.schemas.pipeline_state import (
            MessagingTopic, MessagingEndpoint, UnresolvedEdge,
        )

        def _eps(lst):
            return [
                MessagingEndpoint(
                    service = e.get("service") or "",
                    file    = e.get("file") or "",
                    line    = e.get("line") or 0,
                )
                for e in (lst or [])
                if isinstance(e, dict) and e.get("service")
            ]

        report_messaging_topology: list[MessagingTopic] = [
            MessagingTopic(
                topic            = t.get("topic") or "",
                protocol         = t.get("protocol") or "",
                publishers       = _eps(t.get("publishers")),
                subscribers      = _eps(t.get("subscribers")),
                orphan_endpoints = _eps(t.get("orphan_endpoints")),
            )
            for t in (messaging_topology or [])
            if isinstance(t, dict) and t.get("topic")
        ]
        # ── 9h. Internal frontend↔backend liaison + unresolved cleanup ───────
        # A SPA frontend calls its own backend via relative/baseURL/axios
        # paths (no host, no env) — the resolver can't map those, so they
        # land as contentless `unresolved` shells.  That's NOT external
        # traffic; it's the in-repo frontend→API link.  Deterministically:
        #   * synthesize one ServiceEdge(frontend → backend, http) per SPA
        #     frontend that emitted unresolved HTTP calls, where the
        #     backend = the route-richest non-frontend service;
        #   * drop truly contentless unresolved entries (no raw_value AND
        #     no hostname AND no env-var) — pure noise for operator,
        #     synthesizer, and the SaaS enricher alike.
        # Genuine external unresolved (has host/env, e.g. Stripe) is kept.
        try:
            _SPA_FW = ("react", "vue", "angular", "svelte", "sveltekit",
                       "next", "nuxt", "vite", "preact", "solid", "gatsby",
                       "astro", "remix", "ember", "create-react-app")
            _spa_fe = {
                s.name for s in new_services
                if any(t in (s.framework or "").lower() for t in _SPA_FW)
            }
            # Backend = the non-frontend service serving the most routes;
            # fallback to a non-frontend service that exposes a port.
            _route_counts = {
                n: sum(1 for r in (b.get("routes") or [])
                       if r.get("registered", True))
                for n, b in (_route_by_name or {}).items()
                if n not in _spa_fe
            }
            _backend = ""
            if _route_counts and max(_route_counts.values()) > 0:
                _backend = max(sorted(_route_counts),
                               key=lambda n: _route_counts[n])
            if not _backend:
                for s in new_services:
                    if s.name not in _spa_fe and (s.exposed_ports or []):
                        _backend = s.name
                        break

            _http_protos = {"http", "https", "rest", "", "unknown"}
            _fe_with_http_unres = {
                u.get("from") for u in (unresolved_edge_findings or [])
                if isinstance(u, dict)
                and (u.get("protocol") or "").lower() in _http_protos
                and u.get("from") in _spa_fe
            }
            if _backend:
                _ekeys = {
                    (e.service_from, e.service_to,
                     getattr(e, "protocol", "") or "http")
                    for e in fixed_edges
                }
                for _fe in sorted(x for x in _fe_with_http_unres if x):
                    if _fe == _backend:
                        continue
                    _k = (_fe, _backend, "http")
                    if _k in _ekeys:
                        continue
                    fixed_edges.append(ServiceEdge(
                        service_from=_fe, service_to=_backend,
                        protocol="http", frequency_per_sec=1.0,
                        is_critical=False,
                    ))
                    _ekeys.add(_k)
                    logger.info(
                        "[code_intelligence] synthesized internal edge "
                        "%s → %s (http, SPA→API)", _fe, _backend,
                    )

            # ── Shape F: URL path → route_table matching ──────────────────
            # Every unresolved HTTP edge has a `raw_value` that's a URL
            # (literal, env-var-derived, or f-string fragment).  Many of
            # them have a usable PATH component even when the hostname
            # was indirected through an env var (`f"{base_url}/api/v1/users"`
            # captures the path).  Match that path against every service's
            # registered routes in `report_route_table`; the receiving
            # service is the target.
            #
            # This catches a class of edges that compose/k8s/SCIP all miss:
            # REST calls to peer services where the hostname is dynamic but
            # the URL path is a literal.  No naming convention, no contract
            # file, no SCIP symbol — just "this service hits an endpoint
            # the other service registered."
            try:
                # Build a [(compiled_pattern, route_path, service_name)] index.
                # Path templates use {id} (FastAPI/Express) or :id (Spring)
                # or <int:id> (Flask) — normalise all three to `[^/]+`.
                _route_idx: list[tuple[re.Pattern, str, str]] = []
                _ROUTE_PARAM_RE = re.compile(
                    r"\{[^/{}]+\}|<[^/<>]+>|:[A-Za-z_][A-Za-z0-9_]*"
                )
                for _r in (report_route_table or []):
                    _path = (getattr(_r, "path", "") or "").strip()
                    _svc  = (getattr(_r, "service_name", "") or "").strip()
                    if not _path or not _svc or _path == "/":
                        continue
                    # Build a regex with escaped literal slashes and
                    # `[^/]+` wildcards in place of path params.
                    _pat = re.escape(_path)
                    _pat = re.sub(
                        re.escape(r"\{") + r"[^/{}]+" + re.escape(r"\}"),
                        r"[^/]+", _pat,
                    )
                    _pat = re.sub(
                        re.escape(r"\<") + r"[^/<>]+" + re.escape(r"\>"),
                        r"[^/]+", _pat,
                    )
                    _pat = re.sub(
                        r"\\:[A-Za-z_][A-Za-z0-9_]*",
                        r"[^/]+", _pat,
                    )
                    _route_idx.append((
                        re.compile(r"^" + _pat + r"(?:[/?#].*)?$"),
                        _path, _svc,
                    ))
                # Longer routes first — more specific match wins.
                _route_idx.sort(key=lambda t: -len(t[1]))

                def _extract_url_path(raw: str) -> str | None:
                    """Strip scheme+host from a URL literal; return the path."""
                    if not raw:
                        return None
                    # `http://host:port/path?query` → `/path`
                    _m = re.search(
                        r"""https?://[^/\s'"`]+(/[^\s?#'"`]*)""", raw,
                    )
                    if _m:
                        return _m.group(1) or "/"
                    # f-string or bare path: `f"{base}/api/v1/users"` keeps
                    # `/api/v1/users` as a literal fragment.  Match `/segment`.
                    _m = re.search(
                        r"""(/[A-Za-z][A-Za-z0-9_/.\-{}<>:]+)""", raw,
                    )
                    if _m:
                        _p = _m.group(1)
                        # Filter out non-path leftovers (a single segment
                        # like `/health` is fine; `/something_with_dots`
                        # too — but `/c:` from a Windows path isn't).
                        if not re.match(r"^/[A-Za-z]:?$", _p):
                            return _p
                    return None

                _resolved_via_route = []
                _f_wired = 0
                for _u in (unresolved_edge_findings or []):
                    if not isinstance(_u, dict):
                        continue
                    _src = (_u.get("from") or "").strip()
                    if not _src:
                        continue
                    _path = _extract_url_path(_u.get("raw_value", ""))
                    if not _path:
                        continue
                    _matched_svc = None
                    for _pat, _route, _svc in _route_idx:
                        if _svc.lower() == _src.lower():
                            continue
                        if _pat.match(_path):
                            _matched_svc = _svc
                            break
                    if not _matched_svc:
                        continue
                    _key_pair = (_src.lower(), _matched_svc.lower())
                    if _key_pair in _existing_edge_keys:
                        _resolved_via_route.append(_u)
                        continue
                    _existing_edge_keys.add(_key_pair)
                    fixed_edges.append(ServiceEdge(
                        service_from=_src,
                        service_to=_matched_svc,
                        protocol=(_u.get("protocol") or "http"),
                        frequency_per_sec=1.0,
                        data_size_kb=2.0,
                        is_critical=False,
                        communication_pattern="sync_http",
                        avg_latency_ms=50.0,
                        p99_latency_ms=200.0,
                        request_size_kb=1.0,
                        response_size_kb=3.0,
                    ))
                    _f_wired += 1
                    _resolved_via_route.append(_u)
                # Remove rescued entries from the unresolved list so they
                # don't get dropped as "contentless" or surfaced as warnings.
                if _resolved_via_route:
                    _rids = {id(x) for x in _resolved_via_route}
                    unresolved_edge_findings = [
                        u for u in (unresolved_edge_findings or [])
                        if id(u) not in _rids
                    ]
                logger.info(
                    "[code_intelligence] Shape F URL→route edges: "
                    "%d route(s) indexed across %d service(s), "
                    "derived %d edge(s) from unresolved HTTP findings",
                    len(_route_idx),
                    len({s for _, _, s in _route_idx}),
                    _f_wired,
                )
            except Exception as _exc:
                logger.warning(
                    "[code_intelligence] Shape F URL→route resolution failed: %r",
                    _exc,
                )

            # ── Shape M: semgrep snippet → typed-target identifier ─────────
            # The edge_resolver drops findings whose `url_value` is empty —
            # those are typically Go/Java/Python gRPC dials whose `$TARGET`
            # captured a struct field reference (`svc.ProductCatalogServiceAddr`)
            # rather than a literal URL.  But semgrep's `snippet` (the raw
            # source line) DOES contain the field reference text — and the
            # typed-target identifier (`ProductCatalogServiceAddr`,
            # `NewProductCatalogServiceClient`, `ProductCatalogServiceStub`)
            # uniquely identifies the target service whose name we just
            # need to fuzzy-match against `_known_names`.
            #
            # Recovers a large chunk of `unresolved=N` findings without any
            # rebuild or SCIP fix — the snippet is already in edge_facts
            # (emitted by edge_finder.py), we just weren't reading it.
            try:
                # Patterns that uniquely identify a target service by name:
                #   * `*ServiceAddr` / `*ServiceURL` / `*ServiceHost`
                #     / `*ServiceEndpoint` — Go config-struct fields
                #   * `New*ServiceClient` — Go gRPC client constructor
                #   * `*ServiceStub` — Python gRPC client
                #   * `*ServiceGrpc.` — Java grpc-stub class
                _TARGET_IDENT_RE = re.compile(
                    r"\b(?:New)?"
                    r"([A-Z][A-Za-z0-9]+?)"
                    r"(?:Service)?"
                    r"(?:Addr|Address|URL|Url|Host|Endpoint|"
                    r"Client|Stub|Grpc|Target|Uri)"
                    r"\b"
                )
                # Reuse the env-var prefix resolver (it implements the
                # priority order: exact → startswith → endswith → contains).
                def _resolve_ident_to_service(ident: str) -> str | None:
                    _id_flat = ident.lower().replace("_", "").replace("-", "")
                    if not _id_flat:
                        return None
                    _t = next((n for n in _known_names if n == _id_flat), None)
                    if _t:
                        return _t
                    _t = next(
                        (n for n in sorted(_known_names, key=len)
                         if n.startswith(_id_flat)), None,
                    )
                    if _t:
                        return _t
                    _t = next(
                        (n for n in sorted(_known_names, key=len)
                         if n.endswith(_id_flat)), None,
                    )
                    if _t:
                        return _t
                    return next(
                        (n for n in sorted(_known_names, key=len, reverse=True)
                         if _id_flat and _id_flat in n), None,
                    )

                _m_wired = 0
                _m_scanned = 0
                _m_attempted = 0
                _ef_services_m = (edge_facts or {}).get("services") or {}
                # Build path→service longest-prefix index for src attribution.
                _path_idx_m: list[tuple[str, str]] = []
                for _s in new_services:
                    _sp = (_s.path or "").replace("\\", "/").strip("/")
                    if _sp and _sp != ".":
                        _path_idx_m.append((_sp + "/", _s.name))
                    elif new_services:
                        _path_idx_m.append(("", _s.name))
                _path_idx_m.sort(key=lambda t: len(t[0]), reverse=True)
                for _svc_path_m, _svc_blob_m in _ef_services_m.items():
                    if not isinstance(_svc_blob_m, dict):
                        continue
                    for _f in (_svc_blob_m.get("findings") or []):
                        if not isinstance(_f, dict):
                            continue
                        _proto_m = _f.get("protocol") or ""
                        if _proto_m in ("kafka", "rabbitmq", "nats", "sqs", "pubsub"):
                            continue
                        _snippet = _f.get("snippet") or ""
                        if not _snippet:
                            continue
                        _m_scanned += 1
                        _fp_m = (_f.get("file") or "").replace("\\", "/").lstrip("/")
                        _src_m = next(
                            (name for prefix, name in _path_idx_m
                             if _fp_m.startswith(prefix) or prefix == ""),
                            None,
                        )
                        if not _src_m:
                            continue
                        _src_lc_m = _src_m.lower()
                        for _id_match in _TARGET_IDENT_RE.finditer(_snippet):
                            _ident = _id_match.group(1)
                            # Common non-service words that share the
                            # naming shape — filter them out.
                            if _ident.lower() in (
                                "context", "config", "client", "server",
                                "request", "response", "error", "status",
                                "metadata", "options", "logger", "tracer",
                                "buffer", "string", "bytes", "default",
                                "test", "tests", "internal", "common",
                            ):
                                continue
                            _m_attempted += 1
                            _tgt_m = _resolve_ident_to_service(_ident)
                            if not _tgt_m or _tgt_m.lower() == _src_lc_m:
                                continue
                            _key_pair_m = (_src_lc_m, _tgt_m.lower())
                            if _key_pair_m in _existing_edge_keys:
                                continue
                            _existing_edge_keys.add(_key_pair_m)
                            fixed_edges.append(ServiceEdge(
                                service_from=_src_m,
                                service_to=_tgt_m,
                                # gRPC is the dominant case (struct-field
                                # addresses on Go services); HTTP/REST is
                                # rarer but also detected via path-component
                                # fallbacks already.
                                protocol=("grpc" if _proto_m in ("grpc", "rpc") else "http"),
                                frequency_per_sec=1.0,
                                data_size_kb=5.0,
                                is_critical=False,
                                communication_pattern=(
                                    "sync_grpc" if _proto_m in ("grpc", "rpc")
                                    else "sync_http"
                                ),
                                avg_latency_ms=5.0,
                                p99_latency_ms=20.0,
                                request_size_kb=2.0,
                                response_size_kb=3.0,
                            ))
                            _m_wired += 1
                            break  # one edge per finding is enough
                logger.info(
                    "[code_intelligence] Shape M snippet→identifier edges: "
                    "scanned %d finding(s), attempted %d ident match(es), "
                    "derived %d edge(s)",
                    _m_scanned, _m_attempted, _m_wired,
                )
                # When the regex finds zero candidates despite snippets
                # being present, dump a few samples so we can see what
                # semgrep actually captured (variable names, env-var
                # quotes, literal URLs, …) and tighten the regex.
                if _m_scanned > 0 and _m_attempted == 0:
                    _sample_snippets = []
                    for _svc_blob_dbg in _ef_services_m.values():
                        if not isinstance(_svc_blob_dbg, dict):
                            continue
                        for _f_dbg in (_svc_blob_dbg.get("findings") or []):
                            _s_dbg = (_f_dbg or {}).get("snippet") or ""
                            if _s_dbg.strip():
                                _sample_snippets.append(_s_dbg.strip()[:160])
                                if len(_sample_snippets) >= 5:
                                    break
                        if len(_sample_snippets) >= 5:
                            break
                    logger.info(
                        "[code_intelligence] Shape M sample snippets (for "
                        "regex tuning): %s",
                        _sample_snippets,
                    )
            except Exception as _exc:
                logger.warning(
                    "[code_intelligence] Shape M snippet→identifier failed: %r",
                    _exc,
                )

            # Drop contentless unresolved shells.
            _before = len(unresolved_edge_findings or [])
            unresolved_edge_findings = [
                u for u in (unresolved_edge_findings or [])
                if isinstance(u, dict) and (
                    (u.get("raw_value") or "").strip()
                    or u.get("attempted_hostname")
                    or u.get("attempted_env_var")
                )
            ]
            _dropped = _before - len(unresolved_edge_findings)
            if _dropped:
                logger.info(
                    "[code_intelligence] dropped %d contentless unresolved "
                    "edge(s) (no raw_value/host/env)", _dropped,
                )
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] frontend↔backend resolution failed: %r",
                _exc,
            )

        report_unresolved_edges: list[UnresolvedEdge] = [
            UnresolvedEdge(
                from_service       = u.get("from"),
                raw_value          = u.get("raw_value") or "",
                protocol           = u.get("protocol") or "",
                file               = u.get("file") or "",
                line               = u.get("line") or 0,
                attempted_hostname = u.get("attempted_hostname"),
                attempted_env_var  = u.get("attempted_env_var"),
                closest_match      = u.get("closest_match"),
            )
            for u in (unresolved_edge_findings or [])[:50]
            if isinstance(u, dict)
        ]

        # ── Phase 5: secret / config / review env-var classification ──────────
        # Aggregate the example/default values config_parser already
        # collected (.env values + Spring `${VAR:default}` refs) so the
        # classifier's value-tiebreaker can fire.  Then bucket every var;
        # drives the K8s ConfigMap-vs-Secret split + Terraform secret store.
        _env_defaults: dict[str, str] = {}
        for _svc_cfg in ((config_facts or {}).get("services") or {}).values():
            if not isinstance(_svc_cfg, dict):
                continue
            for _k, _v in (_svc_cfg.get("env_examples") or {}).items():
                _env_defaults.setdefault(_k, _v if _v is not None else "")
            for _ref in (_svc_cfg.get("env_refs") or []):
                _rn = (_ref or {}).get("name")
                if _rn and _rn not in _env_defaults:
                    _rd = _ref.get("default")
                    _env_defaults[_rn] = _rd if _rd is not None else ""
        try:
            from backend.orchestrator.agents.code_intelligence.secret_classifier import (
                classify_env_vars,
            )
            _cls = classify_env_vars(
                required_env_vars, optional_env_vars, _env_defaults,
            )
        except Exception as _exc:
            logger.warning("[code_intelligence] secret classify failed: %r", _exc)
            # Fail safe: everything unknown → review (synthesizer → Secret).
            _cls = {
                "secret": [], "config": [],
                "review": sorted(set(required_env_vars) | set(optional_env_vars)),
            }
        logger.info(
            "[code_intelligence] env classification: secret=%d config=%d review=%d",
            len(_cls["secret"]), len(_cls["config"]), len(_cls["review"]),
        )

        # NOTE: architecture-type classification is deferred until AFTER
        # every Phase-2 resolver has had a chance to mutate `service.kind`.
        # The earlier call here was reading every service as ServiceKind.SERVICE
        # because Phase 2B/2C run below this point — which caused a SPA +
        # 1-backend repo to always classify as MICROSERVICES.  The real
        # `_classify_architecture(...)` call now sits right above the
        # `assembled report` log line, downstream of every kind-setter.
        arch_type: ArchitectureType = ArchitectureType.UNKNOWN

        # ── Phase 2B: frontend shape (STATIC_SITE vs SSR_APP) ────────────────
        # Run BEFORE the cloud-SDK block so downstream logs reflect the
        # final ServiceKind.  Mutates new_services in place: sets `kind`
        # to STATIC_SITE / SSR_APP and updates `build_output_dir` to the
        # canonical per-framework artifact directory.  Services that
        # aren't recognised frontends are left at ServiceKind.SERVICE.
        try:
            from backend.orchestrator.agents.code_intelligence.frontend_shape_resolver import (
                resolve as _resolve_frontend,
            )
            _fe_cfgs = frontend_configs or {}
            for _svc in new_services:
                _fw, _cfg_txt = _fe_cfgs.get(_svc.name, ("", ""))
                _kwargs: dict[str, str] = {}
                if _fw == "next":   _kwargs["next_config_text"]   = _cfg_txt
                if _fw == "nuxt":   _kwargs["nuxt_config_text"]   = _cfg_txt
                if _fw == "astro":  _kwargs["astro_config_text"]  = _cfg_txt
                if _fw == "svelte": _kwargs["svelte_config_text"] = _cfg_txt
                _shape = _resolve_frontend(_svc, **_kwargs)
                if _shape.kind is None:
                    continue
                _svc.kind = _shape.kind
                if _shape.build_output_dir:
                    _svc.build_output_dir = _shape.build_output_dir
                logger.info(
                    "[code_intelligence] frontend_shape: %s → kind=%s out=%s (%s)",
                    _svc.name, _shape.kind.value, _shape.build_output_dir,
                    "; ".join(_shape.reasons),
                )
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] frontend_shape_resolver failed: %r", _exc,
            )

        # ── Phase 2C: workload kind (cron / FaaS / worker) ───────────────────
        # Runs AFTER 2B so STATIC_SITE / SSR_APP services keep their kind;
        # only services still at the default ServiceKind.SERVICE can be
        # reclassified to CRON_JOB / FUNCTION / WORKER / BATCH_JOB.
        try:
            from backend.orchestrator.agents.code_intelligence.workload_kind_resolver import (
                scan_grep_lines as _wk_scan_lines,
                hits_for_service   as _wk_filter,
                resolve            as _resolve_workload,
            )
            _cron_hits_all, _handler_hits_all = _wk_scan_lines(workload_grep_lines or [])
            _wk_cfgs = workload_configs or {}
            for _svc in new_services:
                if _svc.kind != ServiceKind.SERVICE:
                    continue  # frontend shape already locked this in
                _crons, _handlers = _wk_filter(_cron_hits_all, _handler_hits_all, _svc)
                _files = _wk_cfgs.get(_svc.name) or {}
                _shape = _resolve_workload(
                    _svc,
                    cron_hits=_crons,
                    handler_hits=_handlers,
                    serverless_yml=_files.get("serverless.yml") or _files.get("serverless.yaml") or "",
                    sam_template=_files.get("template.yaml") or _files.get("template.yml") or "",
                    host_json=_files.get("host.json") or "",
                )
                if _shape.kind is None:
                    continue
                _svc.kind = _shape.kind
                if _shape.schedule:
                    _svc.schedule = _shape.schedule
                if _shape.handler:
                    _svc.handler = _shape.handler
                logger.info(
                    "[code_intelligence] workload_kind: %s → kind=%s schedule=%r handler=%r (%s)",
                    _svc.name, _shape.kind.value,
                    _shape.schedule, _shape.handler,
                    "; ".join(_shape.reasons),
                )
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] workload_kind_resolver failed: %r", _exc,
            )

        # ── Phase 2D: runtime signals (GPU / WS / SSE / gRPC / spot) ─────────
        # Runs AFTER 2B + 2C so ServiceKind is final — spot_eligible is
        # derived from kind.  Mutates each service's runtime_signals.
        try:
            from backend.orchestrator.agents.code_intelligence.runtime_signals_resolver import (
                scan_grep_lines as _rs_scan_lines,
                hits_for_service   as _rs_filter,
                resolve            as _resolve_runtime,
            )
            _rs_all = _rs_scan_lines(runtime_signals_grep_lines or [])
            for _svc in new_services:
                _svc_hits = _rs_filter(_rs_all, _svc)
                _svc.runtime_signals = _resolve_runtime(_svc, _svc_hits)
                if (_svc.runtime_signals.needs_gpu
                        or _svc.runtime_signals.long_lived_connections
                        or _svc.runtime_signals.spot_eligible
                        or _svc.runtime_signals.model_files):
                    logger.info(
                        "[code_intelligence] runtime_signals: %s "
                        "gpu=%s long_lived=%s sticky=%s spot=%s models=%s",
                        _svc.name,
                        _svc.runtime_signals.needs_gpu,
                        _svc.runtime_signals.long_lived_connections,
                        _svc.runtime_signals.sticky_sessions,
                        _svc.runtime_signals.spot_eligible,
                        _svc.runtime_signals.model_files,
                    )
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] runtime_signals_resolver failed: %r", _exc,
            )

        # ── Phase 2J: compliance signals (PII / HIPAA / region) ──────────────
        # Single-object output; defaults to all-negative when nothing detected.
        compliance_signals_out = None
        try:
            from backend.orchestrator.agents.code_intelligence.compliance_resolver import (
                scan_grep_lines as _comp_scan_lines,
                resolve         as _resolve_compliance,
            )
            _comp_hits = _comp_scan_lines(compliance_grep_lines or [])
            if _comp_hits:
                compliance_signals_out = _resolve_compliance(_comp_hits)
                if (compliance_signals_out.pii_detected
                        or compliance_signals_out.hipaa_indicated
                        or compliance_signals_out.region_pins):
                    logger.info(
                        "[code_intelligence] compliance: pii=%s hipaa=%s regions=%s",
                        compliance_signals_out.pii_fields,
                        compliance_signals_out.hipaa_indicated,
                        compliance_signals_out.region_pins,
                    )
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] compliance_resolver failed: %r", _exc,
            )

        # ── Phase 2I: domain requirements ────────────────────────────────────
        # Aggregate every CORS / OAuth / webhook / public-URL hostname into
        # DomainRequirement entries; the proposer uses them to emit ACM /
        # Key Vault / GCP certs, DNS records, and CORS configuration.
        domain_requirements_out: list = []
        try:
            from backend.orchestrator.agents.code_intelligence.domain_resolver import (
                scan_grep_lines as _dom_scan_lines,
                resolve         as _resolve_domains,
            )
            _dom_hits = _dom_scan_lines(domain_grep_lines or [])
            if _dom_hits:
                domain_requirements_out = _resolve_domains(_dom_hits)
                logger.info(
                    "[code_intelligence] domains: %s",
                    ", ".join(
                        f"{d.host}({'+'.join(d.sources)}"
                        f"{',tls' if d.needs_tls else ''})"
                        for d in domain_requirements_out
                    ),
                )
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] domain_resolver failed: %r", _exc,
            )

        # ── Phase 2H: data platform integrations ─────────────────────────────
        # Aggregate hits into DataPlatformIntegration entries.  Independent
        # of other Phase-2 outputs.
        data_integrations_out: list = []
        try:
            from backend.orchestrator.agents.code_intelligence.data_platform_resolver import (
                scan_grep_lines      as _dp_scan_lines,
                resolve              as _resolve_data,
                make_file_to_service as _dp_make_f2s,
            )
            _dp_hits = _dp_scan_lines(data_platform_grep_lines or [])
            if _dp_hits:
                data_integrations_out = _resolve_data(
                    _dp_hits, _dp_make_f2s(new_services),
                )
                logger.info(
                    "[code_intelligence] data_platforms: %s",
                    ", ".join(
                        f"{d.kind}(refs={len(d.references)}"
                        f"{',provision' if d.requires_provisioning else ''})"
                        for d in data_integrations_out
                    ),
                )
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] data_platform_resolver failed: %r", _exc,
            )

        # ── Phase 2H fallback A: file-presence detection ─────────────────────
        # Consumes `data_platform_file_presence` (pre-computed in _execute,
        # where vcs is in scope).  The megapattern grep is capped at 200
        # results in grep_repo() to keep ws_collect bounded — on dbt repos
        # the SQL/macro tree easily exceeds that cap before grep reaches
        # the root-level YAML, so `dbt_project.yml` vanishes behind the
        # noise.  The pre-probe direct `ls` bypasses that cap.
        try:
            from backend.shared.schemas.pipeline_state import DataPlatformIntegration
            _existing_kinds_pre = {d.kind for d in data_integrations_out}
            _FILE_PRESENCE: dict[str, tuple[str, bool]] = {
                # path (under /repo) → (kind, requires_provisioning)
                "dbt_project.yml":           ("dbt",        True),
                "dbt_project.yaml":          ("dbt",        True),
                "profiles.yml":              ("dbt",        True),
                # Snowflake CLI projects ship a Snowfile.
                "Snowfile":                  ("snowflake",  False),
                # Databricks asset bundles.
                "databricks.yml":            ("databricks", False),
                "databricks.yaml":           ("databricks", False),
            }
            _presence_map = data_platform_file_presence or {}
            for _rel, (_kind, _provision) in _FILE_PRESENCE.items():
                if _kind in _existing_kinds_pre:
                    continue
                if not _presence_map.get(_rel):
                    continue
                data_integrations_out.append(
                    DataPlatformIntegration(
                        kind=_kind,
                        references=[],
                        requires_provisioning=_provision,
                    )
                )
                _existing_kinds_pre.add(_kind)
                logger.info(
                    "[code_intelligence] data_platform[file-presence]: "
                    "%s (matched /repo/%s, provision=%s)",
                    _kind, _rel, _provision,
                )
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] data_platform file-presence check "
                "failed: %r", _exc,
            )

        # ── Phase 2H fallback B: dep-based data-platform detection ───────────
        # The grep-based resolver above misses projects where the source has
        # no plain `import dbt.` lines (e.g. jaffle_shop_duckdb: the entire
        # project is SQL + jinja, no Python source files for grep to hit).
        # The package set is the strongest signal here — if a project depends
        # on dbt-core / snowflake-connector-python / google-cloud-bigquery /
        # etc., the integration is real even when the resolver returned [].
        #
        # `requires_provisioning=True` for dbt because we can stand up the
        # runtime ourselves (a containerised `dbt build` job).  Warehouses
        # (BQ/Snowflake/Redshift/Databricks) stay `False` — those are
        # pre-existing externally-managed; we just need creds, not IaC.
        try:
            from backend.shared.schemas.pipeline_state import DataPlatformIntegration
            _existing_kinds = {d.kind for d in data_integrations_out}
            _DEP_TO_PLATFORM = {
                # dep substring → (data_platform kind, requires_provisioning)
                "dbt-core":                       ("dbt",        True),
                "dbt-duckdb":                     ("dbt",        True),
                "dbt-bigquery":                   ("dbt",        True),
                "dbt-snowflake":                  ("dbt",        True),
                "dbt-redshift":                   ("dbt",        True),
                "dbt-databricks":                 ("dbt",        True),
                "dbt-postgres":                   ("dbt",        True),
                "dbt-spark":                      ("dbt",        True),
                "google-cloud-bigquery":          ("bigquery",   False),
                "snowflake-connector-python":     ("snowflake",  False),
                "snowflake-sqlalchemy":           ("snowflake",  False),
                "redshift_connector":             ("redshift",   False),
                "redshift-connector":             ("redshift",   False),
                "databricks-sdk":                 ("databricks", False),
                "databricks-sql-connector":       ("databricks", False),
            }
            # Flatten ecosystem-keyed deps (`dependencies["python"] = {...}`)
            # OR a flat `{name: ver}` shape — `_assemble_report` builds both
            # depending on whether SBOM packages were available.
            _all_dep_names: set[str] = set()
            for _eco_or_name, _val in (dependencies or {}).items():
                if isinstance(_val, dict):
                    _all_dep_names.update(_val.keys())
                else:
                    _all_dep_names.add(_eco_or_name)
            _all_dep_names = {n.lower() for n in _all_dep_names}
            for _dep, (_plat_kind, _provision) in _DEP_TO_PLATFORM.items():
                if _plat_kind in _existing_kinds:
                    continue
                if any(_dep in _n for _n in _all_dep_names):
                    data_integrations_out.append(
                        DataPlatformIntegration(
                            kind=_plat_kind,
                            references=[],
                            requires_provisioning=_provision,
                        )
                    )
                    _existing_kinds.add(_plat_kind)
                    logger.info(
                        "[code_intelligence] data_platform[dep-fallback]: "
                        "%s (matched dep %r, provision=%s)",
                        _plat_kind, _dep, _provision,
                    )
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] data_platform dep-fallback failed: %r",
                _exc,
            )

        # ── Phase 2H side-effect: dbt projects are batch jobs ────────────────
        # The workload_kind_resolver upstream only flips kind when it sees
        # @cron / handler patterns; a dbt project has neither (it's a CLI
        # invocation triggered by a schedule outside the repo).  If we
        # detected dbt requires_provisioning and there is exactly one
        # service still at the default kind=SERVICE, reclassify it as
        # BATCH_JOB so per-service compute platform routing picks
        # aws_batch / cloud_run_jobs / container_app_jobs instead of a
        # long-running Fargate task that idles burning money.
        try:
            _has_dbt_provision = any(
                d.kind == "dbt" and d.requires_provisioning
                for d in data_integrations_out
            )
            if _has_dbt_provision:
                _candidates = [s for s in new_services
                               if s.kind == ServiceKind.SERVICE]
                if len(_candidates) == 1:
                    _candidates[0].kind = ServiceKind.BATCH_JOB
                    logger.info(
                        "[code_intelligence] batch_job reclassify: %s → "
                        "BATCH_JOB (dbt project — one-shot transform, not "
                        "a long-running service)",
                        _candidates[0].name,
                    )
                    # Defaults for dbt batch invocation.  Without these the
                    # iac_generator would emit a Container App Job / Batch
                    # JobDefinition with no command and no trigger, and the
                    # operator would have to fill them in manually.
                    #
                    # `dbt build --profiles-dir /etc/dbt` works for any dbt
                    # project that ships a profiles.yml mounted at the
                    # canonical location (the storage spec for /etc/dbt
                    # secret is emitted in Phase 4).  `0 2 * * *` (daily
                    # 02:00 UTC) is a sensible analytics default — outside
                    # peak load, batched once a day matches how most teams
                    # actually run dbt.  Both are flagged on the wizard so
                    # the operator can override before Terraform synthesis.
                    _dbt_svc = _candidates[0]
                    if not _dbt_svc.start_command:
                        _dbt_svc.start_command = (
                            "dbt build --profiles-dir /etc/dbt"
                        )
                        logger.info(
                            "[code_intelligence] dbt defaults: start_command=%r",
                            _dbt_svc.start_command,
                        )
                    if not _dbt_svc.schedule:
                        _dbt_svc.schedule = "0 2 * * *"
                        logger.info(
                            "[code_intelligence] dbt defaults: schedule=%r "
                            "(daily 02:00 UTC — overridable on wizard review)",
                            _dbt_svc.schedule,
                        )
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] dbt batch_job reclassify failed: %r",
                _exc,
            )

        # ── Phase 2H side-effect: re-stamp workload profiles for any service
        # that just had its kind flipped.  workload_profiles is built EARLIER
        # in _assemble_report (before Phase-2 data_platform detection runs),
        # so any profile we generated for a service that's now BATCH_JOB /
        # CRON_JOB / FUNCTION / WORKER still carries the long-running-server
        # defaults (QPS=5.0, balanced).  Rebuild those entries with the
        # correct triggered-workload shape.
        try:
            _NON_SERVICE_KINDS_POST = {
                ServiceKind.BATCH_JOB, ServiceKind.CRON_JOB,
                ServiceKind.FUNCTION,  ServiceKind.WORKER,
            }
            _svc_by_name = {s.name: s for s in new_services}
            for _i, _prof in enumerate(workload_profiles):
                _svc = _svc_by_name.get(_prof.service_name)
                if _svc is None:
                    continue
                if getattr(_svc, "kind", ServiceKind.SERVICE) not in _NON_SERVICE_KINDS_POST:
                    continue
                # Force CPU_BOUND for non-service kinds — they exist to do
                # work, not fan out network I/O, regardless of language.
                #
                # Prior version promoted only `BALANCED → CPU_BOUND` and
                # respected upstream IO/CPU/MEM picks.  That broke when
                # the language detector started returning "Python" for
                # jaffle_shop_duckdb: the upstream profiler then set
                # _wtype=IO_BOUND from `Python in _LANG_IO`, the re-stamp
                # left it alone, and CPU/mem fell back to 0.25/256Mi —
                # nowhere near enough for a real dbt transform.  Earlier
                # "correct" CPU_BOUND output happened only because
                # language was blank, hitting the BALANCED fallthrough.
                # Name keywords like "worker" / "processor" still bias
                # the broader profiler upstream, but for *this* kind the
                # workload shape is unambiguous: batch transforms / cron
                # tasks / FaaS handlers / queue workers are CPU work.
                _new_wt = WorkloadType.CPU_BOUND
                # MEMORY_BOUND from a name keyword survives (e.g. a
                # service literally named "*-cache-worker").
                if _prof.workload_type == WorkloadType.MEMORY_BOUND:
                    _new_wt = WorkloadType.MEMORY_BOUND
                    _cpu, _mem = "0.25", "512Mi"
                else:
                    _cpu, _mem = "0.5", "512Mi"
                workload_profiles[_i] = _prof.model_copy(update={
                    "workload_type":       _new_wt,
                    "estimated_qps":       0.0,
                    "recommended_replicas": 1,
                    "is_bottleneck":       False,
                    "is_hot_path":         False,
                    "recommended_cpu":     _cpu,
                    "recommended_memory":  _mem,
                    "notes": (
                        f"non-service workload (kind={_svc.kind.value}) — "
                        "scales to zero between invocations, no steady-state QPS"
                    ),
                })
                logger.info(
                    "[code_intelligence] workload_profile re-stamped for %s: "
                    "kind=%s qps=0.0 cpu=%s mem=%s",
                    _svc.name, _svc.kind.value, _cpu, _mem,
                )
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] workload re-stamp failed: %r", _exc,
            )

        # ── Phase 2H side-effect: dbt → frameworks["python"] ─────────────────
        # The per-service framework detection only picks up classic web
        # frameworks (Django/FastAPI/Flask/...).  When the project is a
        # dbt monorepo the `frameworks` dict ends up empty and Step 3 of
        # the wizard has nothing to show; surface "dbt" there so the
        # framework chips on the architecture page aren't empty.
        try:
            if any(d.kind == "dbt" for d in data_integrations_out):
                _existing = frameworks.get("python", "")
                _fw_list = [f.strip() for f in _existing.split(",") if f.strip()]
                if "dbt" not in _fw_list:
                    _fw_list.append("dbt")
                    frameworks["python"] = ", ".join(sorted(_fw_list))
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] dbt framework tag failed: %r", _exc,
            )

        # ── Phase 2H side-effect: scrub HTTP-service fields for batch kinds ──
        # exposed_ports / health_port / health_endpoint / ingress_routes /
        # api_gateway_* / hpa_* are all meaningful only for long-running
        # request servers.  When the only service was reclassified to
        # BATCH_JOB / CRON_JOB / FUNCTION / WORKER, leaving these populated
        # propagates a fabricated port + health probe into the generated IaC.
        # On jaffle_shop_duckdb specifically the report carried
        # exposed_ports=[8080] / health_port=8080 even though the dbt
        # project never binds anything — the iac_generator would otherwise
        # emit an ingress + ALB listener pointing at a port that responds
        # to nothing.
        try:
            _NON_SERVICE_KINDS_SCRUB = {
                ServiceKind.BATCH_JOB, ServiceKind.CRON_JOB,
                ServiceKind.FUNCTION,  ServiceKind.WORKER,
            }
            for _svc in new_services:
                if getattr(_svc, "kind", ServiceKind.SERVICE) in _NON_SERVICE_KINDS_SCRUB:
                    if _svc.exposed_ports or _svc.health_port or _svc.health_endpoint:
                        logger.info(
                            "[code_intelligence] scrubbing HTTP fields on %s "
                            "(kind=%s): ports=%s health_port=%d health_endpoint=%r",
                            _svc.name, _svc.kind.value,
                            _svc.exposed_ports, _svc.health_port,
                            _svc.health_endpoint,
                        )
                    _svc.exposed_ports = []
                    _svc.health_port = 0
                    _svc.health_endpoint = ""
            # Top-level scrub: only if EVERY service is a non-service kind
            # (a polyglot monorepo with one batch_job + one long-running
            # API should keep the API's port/health on the top-level
            # summary).
            if new_services and all(
                getattr(s, "kind", ServiceKind.SERVICE) in _NON_SERVICE_KINDS_SCRUB
                for s in new_services
            ):
                if exposed_ports or health_port or health_endpoint or ingress_routes:
                    logger.info(
                        "[code_intelligence] scrubbing top-level HTTP fields "
                        "(all services are non-service kinds): "
                        "exposed_ports=%s health_port=%d health_endpoint=%r "
                        "ingress_routes=%d",
                        exposed_ports, health_port, health_endpoint,
                        len(ingress_routes),
                    )
                exposed_ports = []
                health_port = 0
                health_endpoint = ""
                ingress_routes = []
                api_gateway_type = ""
                enable_hpa = False
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] HTTP-field scrub failed: %r", _exc,
            )

        # ── Phase 2G: workflow / orchestrator artifacts ──────────────────────
        # Aggregate hits into WorkflowDefinition entries.  No dependence on
        # any other Phase-2 output; can run anywhere in this section.
        workflows_out: list = []
        try:
            from backend.orchestrator.agents.code_intelligence.workflow_resolver import (
                scan_grep_lines as _wf_scan_lines,
                resolve         as _resolve_workflows,
            )
            _wf_hits = _wf_scan_lines(workflow_grep_lines or [])
            if _wf_hits:
                workflows_out = _resolve_workflows(_wf_hits)
                logger.info(
                    "[code_intelligence] workflows: %s",
                    ", ".join(f"{w.kind}={w.name}" for w in workflows_out),
                )
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] workflow_resolver failed: %r", _exc,
            )

        # ── Phase 2E: observability backends ─────────────────────────────────
        # Aggregate detected SDKs into ObservabilityBackend entries; the
        # `needs_collector` / `needs_sidecar` flags drive proposer-side
        # decisions (synthetic OTLP collector deployment, DD/NR sidecar
        # injection).  Failure leaves the report's slot empty — proposer
        # falls back to "no observability declared."
        observability_backends_out: list = []
        try:
            from backend.orchestrator.agents.code_intelligence.observability_resolver import (
                scan_grep_lines     as _obs_scan_lines,
                resolve             as _resolve_obs,
                make_file_to_service as _obs_make_f2s,
            )
            _obs_hits = _obs_scan_lines(observability_grep_lines or [])
            if _obs_hits:
                observability_backends_out = _resolve_obs(
                    _obs_hits, _obs_make_f2s(new_services),
                )
                _summary = ", ".join(
                    f"{b.kind}(refs={len(b.references)}"
                    f"{',collector' if b.needs_collector else ''}"
                    f"{',sidecar'   if b.needs_sidecar   else ''})"
                    for b in observability_backends_out
                )
                logger.info(
                    "[code_intelligence] observability: %s", _summary,
                )
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] observability_resolver failed: %r", _exc,
            )

        # ── Phase 2E side-effect: ext_svcs(tracing) → ObservabilityBackend ───
        # The compose / k8s / dependency-tag based extractor produces
        # entries like `ExternalService(type=TRACING, name="opentelemetry",
        # source="env-prefix:OTEL_")` long before the grep-based
        # observability_resolver runs.  When the source-grep doesn't fire
        # (microservices-demo's OpenTelemetry imports are partially in
        # generated proto code that semgrep skips), the resolver's output
        # is empty and the proposer wrongly concludes "no observability."
        # Bridge the slots: any tracing entry in ext_svcs that hasn't
        # already produced an ObservabilityBackend gets one synthesised.
        try:
            from backend.shared.schemas.pipeline_state import ObservabilityBackend
            _NAME_TO_KIND = {
                "opentelemetry": "otlp",
                "otlp":          "otlp",
                "datadog":       "datadog",
                "dd":            "datadog",
                "newrelic":      "newrelic",
                "new-relic":     "newrelic",
                "sentry":        "sentry",
                "prometheus":    "prometheus",
            }
            _kinds_have = {b.kind for b in observability_backends_out}
            for _ext in ext_svcs:
                if getattr(_ext.type, "value", str(_ext.type)).lower() not in (
                    "tracing", "monitoring",
                ):
                    continue
                _ekey = (
                    _ext.name.lower()
                    if _ext.name else ""
                )
                _kind = _NAME_TO_KIND.get(_ekey)
                if not _kind:
                    # `_ext.subtype` (if present) often carries the family:
                    # e.g. type=tracing, subtype=opentelemetry.
                    _sub = getattr(_ext, "subtype", "") or ""
                    _kind = _NAME_TO_KIND.get(_sub.lower())
                if not _kind or _kind in _kinds_have:
                    continue
                # If any new_service already exists with this name, an
                # OTLP collector is already deployed (microservices-demo
                # ships otelcollector as a service).  Otherwise the
                # proposer needs to add one.
                _has_collector_svc = any(
                    "otelcollector" in s.name.lower()
                    or "otel-collector" in s.name.lower()
                    or "collector" == s.name.lower()
                    for s in new_services
                )
                # Datadog/New Relic always need a sidecar/daemonset.
                _needs_sidecar = _kind in ("datadog", "newrelic")
                observability_backends_out.append(ObservabilityBackend(
                    kind=_kind,
                    references=[],
                    needs_collector=(_kind == "otlp") and not _has_collector_svc,
                    needs_sidecar=_needs_sidecar,
                ))
                _kinds_have.add(_kind)
                logger.info(
                    "[code_intelligence] observability[ext-svc bridge]: "
                    "%s (from ext_svc name=%r, needs_collector=%s, needs_sidecar=%s)",
                    _kind, _ext.name,
                    (_kind == "otlp") and not _has_collector_svc,
                    _needs_sidecar,
                )
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] observability ext-svc bridge failed: %r",
                _exc,
            )

        # ── Phase 2A: cloud SDK call sites → required_cloud_resources ────────
        # Aggregate ScanHits from the sandbox grep into CloudResourceRef
        # entries and union each service's IAM actions.  Pure-function call;
        # any failure leaves the new schema slots at their defaults so the
        # rest of the report still renders.
        required_cloud_resources_out = []
        try:
            from backend.orchestrator.agents.code_intelligence.cloud_sdk_resolver import (
                scan_grep_lines, resolve, make_file_to_service,
                finalise_provider_any,
            )
            grep_lines = cloud_sdk_grep_lines or []
            _hits = scan_grep_lines(grep_lines) if grep_lines else []
            # Module A — dependency-manifest detection.  Run HERE (not in
            # the pre-pass) so it sees the authoritative aggregated
            # `dependencies` map built earlier in this method, which is
            # lockfile-resolved and richer than per-service parsed deps.
            try:
                from backend.orchestrator.agents.code_intelligence.dependency_cloud_resolver import (
                    resolve_dependencies as _resolve_deps,
                )
                _dep_hits = _resolve_deps(dependencies or {}, new_services)
                if _dep_hits:
                    _hits.extend(_dep_hits)
                    logger.info(
                        "[code_intelligence] dependency_cloud_resolver (Module A): "
                        "%d hit(s) from %d dep(s)",
                        len(_dep_hits),
                        sum(len(v) for v in (dependencies or {}).values()
                            if isinstance(v, dict)) or len(dependencies or {}),
                    )
            except Exception as _exc_a:
                logger.warning(
                    "[code_intelligence] dependency_cloud_resolver failed: %r", _exc_a,
                )
            # Fold in Module B (declarative readers) hits from the pre-pass.
            if iac_bundle and getattr(iac_bundle, "extra_hits", None):
                _hits.extend(iac_bundle.extra_hits)
            if _hits:
                _resolved = resolve(_hits, make_file_to_service(new_services))
                required_cloud_resources_out = _resolved.resources
                # Module B's properties bag merges in by (kind, provider, name).
                # Reader-supplied props (region, sku, indexes, …) augment the
                # `provider` / `sdk` keys that resolve() already populated.
                _extra_props = getattr(iac_bundle, "extra_properties", {}) or {}
                if _extra_props:
                    for _r in required_cloud_resources_out:
                        _k = (_r.kind, _r.properties.get("provider", ""), _r.name)
                        _add = _extra_props.get(_k) or {}
                        if _add:
                            _r.properties.update({k: str(v) for k, v in _add.items()})
                # Lift provider="any" entries when env hostnames or sibling
                # AWS/Azure/GCP confirmations make the cloud unambiguous.
                _env_values: dict[str, str] = {}
                for _svc in new_services:
                    if getattr(_svc, "env_vars", None):
                        for _k_e, _v_e in _svc.env_vars.items():
                            if isinstance(_k_e, str) and isinstance(_v_e, str):
                                _env_values.setdefault(_k_e, _v_e)
                _lifted = finalise_provider_any(
                    required_cloud_resources_out,
                    env_values=_env_values,
                    target_cloud="",
                )
                for _svc in new_services:
                    _iam = _resolved.iam_by_service.get(_svc.name) or []
                    if _iam:
                        _svc.iam_actions = sorted(set(_svc.iam_actions) | set(_iam))
                logger.info(
                    "[code_intelligence] cloud_sdk_resolver: %d resource(s), iam by svc=%s, lifted_any=%d",
                    len(required_cloud_resources_out),
                    {s: len(a) for s, a in _resolved.iam_by_service.items()},
                    _lifted,
                )
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] cloud_sdk_resolver failed: %r", _exc,
            )

        # ── Phase 2F: auth providers + feature flags + secrets backend ──────
        # Runs AFTER 2A so required_cloud_resources_out is available for
        # derive_secrets_backend (which counts Secrets Manager / SSM /
        # Key Vault / Secret Manager / Vault references).
        auth_providers_out: list = []
        feature_flag_backends_out: list = []
        secrets_backend_out = None  # leave default if anything fails
        try:
            from backend.orchestrator.agents.code_intelligence.integrations_resolver import (
                scan_grep_lines      as _int_scan_lines,
                resolve_auth         as _resolve_auth,
                resolve_feature_flags as _resolve_flags,
                derive_secrets_backend as _derive_secrets,
                make_file_to_service as _int_make_f2s,
            )
            _int_hits = _int_scan_lines(integrations_grep_lines or [])
            _int_f2s = _int_make_f2s(new_services)
            if _int_hits:
                auth_providers_out         = _resolve_auth(_int_hits, _int_f2s)
                feature_flag_backends_out  = _resolve_flags(_int_hits, _int_f2s)
            secrets_backend_out = _derive_secrets(
                required_cloud_resources_out, _int_hits,
            )
            if auth_providers_out or feature_flag_backends_out or secrets_backend_out:
                logger.info(
                    "[code_intelligence] integrations: auth=%s flags=%s secrets=%s",
                    [a.provider for a in auth_providers_out],
                    [f.provider for f in feature_flag_backends_out],
                    secrets_backend_out.value if secrets_backend_out else "none",
                )
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] integrations_resolver failed: %r", _exc,
            )

        # Evidence-based classification — every Phase-2 resolver has now
        # had a chance to set `service.kind`, so the classifier sees the
        # final shape of the topology (STATIC_SITE / SSR_APP / FUNCTION /
        # CRON_JOB / WORKER / MOBILE_CLIENT / DESKTOP_CLIENT / SERVICE).
        arch_type = self._classify_architecture(
            new_services, fixed_edges, report_messaging_topology, ext_svcs,
        )

        # ── Phase 2L: container registry planner ─────────────────────────────
        # Emit one ContainerImagePlan per service that actually produces a
        # container image — i.e. NOT STATIC_SITE (CDN-hosted SPA), NOT
        # MOBILE_CLIENT (app store distribution), NOT DESKTOP_CLIENT
        # (installer / auto-update channel).
        #
        # The registry string follows the schema's enum ("ecr" / "acr" /
        # "gar" / "ghcr" / "dockerhub").  `container_registry` is currently
        # hardcoded to a `nephelixacr.azurecr.io` ACR instance below — every
        # plan therefore lands on `acr`.  When cloud_selector starts driving
        # this dynamically the registry string here should switch with it.
        container_image_plans_out: list = []
        try:
            from backend.shared.schemas.pipeline_state import ContainerImagePlan
            _NON_IMAGE_KINDS = {
                ServiceKind.STATIC_SITE,
                ServiceKind.MOBILE_CLIENT,
                ServiceKind.DESKTOP_CLIENT,
            }
            for _svc in new_services:
                if getattr(_svc, "kind", ServiceKind.SERVICE) in _NON_IMAGE_KINDS:
                    continue
                # Repo path is the service name in lower-kebab — same
                # convention iac_generator uses when it constructs
                # azurerm_container_registry / aws_ecr_repository blocks.
                _repo = re.sub(r"[^a-z0-9-]+", "-",
                               _svc.name.lower()).strip("-") or "app"
                container_image_plans_out.append(ContainerImagePlan(
                    service_name=_svc.name,
                    registry="acr",
                    repo_path=_repo,
                    needs_iam_for_pull=True,
                ))
                # Cross-wire onto the service itself so per-service Helm /
                # K8s manifest generators don't need a second lookup.
                if hasattr(_svc, "container_registry_repo"):
                    _svc.container_registry_repo = _repo
            if container_image_plans_out:
                logger.info(
                    "[code_intelligence] container_image_plans: %d plan(s) "
                    "(registry=acr): %s",
                    len(container_image_plans_out),
                    ", ".join(p.repo_path for p in container_image_plans_out),
                )
        except Exception as _exc:
            logger.warning(
                "[code_intelligence] registry planner failed: %r", _exc,
            )

        logger.info(
            "[code_intelligence] assembled report: services=%d languages=%s arch=%s ci=%s",
            len(new_services), languages, arch_type, ci_cd_platform,
        )

        return ArchitectureReport(
            languages                 = languages,
            primary_language          = primary_language,
            frameworks                = frameworks,
            package_managers          = package_managers,
            runtime_versions          = runtime_versions,
            architecture_type         = arch_type,
            services                  = new_services,
            services_edges            = fixed_edges,
            services_workload_profiles= workload_profiles,
            dependencies              = dependencies,
            messaging_topology        = report_messaging_topology,
            unresolved_edges          = report_unresolved_edges,
            route_table               = report_route_table,
            required_env_vars         = sorted(required_env_vars),
            secret_env_vars           = _cls["secret"],
            config_env_vars           = _cls["config"],
            review_env_vars           = _cls["review"],
            exposed_ports             = exposed_ports,
            external_services         = ext_svcs,
            entry_point               = entry_point,
            start_command             = start_command,
            build_command             = build_command,
            build_output_dir          = build_output_dir,
            health_endpoint           = health_endpoint,
            health_port               = health_port,
            has_dockerfile            = has_dockerfile,
            has_compose               = has_compose,
            has_helm_chart            = (iac_flags or {}).get("has_helm_chart", False),
            has_terraform             = (iac_flags or {}).get("has_terraform", False),
            has_kubernetes_manifests  = (iac_flags or {}).get("has_kubernetes_manifests", False),
            build_tool                = build_tool,
            min_replicas              = 1,
            min_cpu                   = "0.25",
            min_memory                = "256Mi",
            ci_cd_platform            = ci_cd_platform,
            ci_cd_config_path         = ci_cd_config_path,
            deployment_target         = deployment_target,
            base_image                = report_base_image,
            dockerfile_path           = dockerfile_path,
            compose_path              = compose_path,
            healthcheck_path          = health_endpoint or "",
            volume_mounts             = volume_mounts,
            storage_specs             = storage_specs,
            config_specs              = config_specs,
            ingress_routes            = ingress_routes,
            security_specs            = SecuritySpec(),
            node_affinity_specs       = node_affinity_specs,
            container_registry        = "nephelixacr.azurecr.io",
            image_pull_policy         = "IfNotPresent",
            api_gateway_type          = api_gateway_type,
            enable_hpa                = enable_hpa,
            hpa_target_cpu_percent    = 80,
            hpa_target_memory_percent = 70,
            hpa_min_replicas          = 1,
            hpa_max_replicas          = 10,
            required_cloud_resources  = required_cloud_resources_out,
            observability_backends    = observability_backends_out,
            auth_providers            = auth_providers_out,
            feature_flag_backends     = feature_flag_backends_out,
            workflows                 = workflows_out,
            data_integrations         = data_integrations_out,
            domain_requirements       = domain_requirements_out,
            container_image_plans     = container_image_plans_out,
            **({"secrets_backend": secrets_backend_out} if secrets_backend_out is not None else {}),
            **({"compliance_signals": compliance_signals_out} if compliance_signals_out is not None else {}),
        )
if __name__ == "__main__":
    async def main():
        agent = CodeIntelligenceAgent()

        state = PipelineState(
            repo_url="https://github.com/aws-samples/recipe-ai",
            run_id=str(uuid4()),
            user_id="test_user"
        )

        result = await agent._execute(state)
        from pathlib import Path
        Path("output.txt").write_text(str(result), encoding="utf-8")

    asyncio.run(main())
