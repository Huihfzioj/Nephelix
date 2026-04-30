import base64
import datetime
from pathlib import Path
from typing import Any
from backend.orchestrator.agents.base import BaseAgent
from backend.shared.schemas.pipeline_state import PipelineState, ArchitectureReport, ArchitectureType, ServiceEdge
from backend.orchestrator.agents.groq_key_rotator import GroqKeyRotator
import logging
from uuid import uuid4
import re
import json
import asyncio
from langchain_nvidia_ai_endpoints import ChatNVIDIA
from langchain.agents import create_agent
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

# Tools whose output forms the authoritative structural skeleton (ground truth).
# They are run deterministically before the LLM and must NOT be re-run by the LLM.
STRUCTURAL_PREFETCH_TOOLS = {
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
SYSTEM_PROMPT = r"""
You are a code intelligence agent.

## Your role: enhance a pre-built structural skeleton
The user message contains four pre-computed sections:
1. REPOSITORY METADATA — GitHub API data (languages, description, default branch)
2. STRUCTURAL SKELETON — deterministically parsed from docker-compose.yml and IaC files.
   This is GROUND TRUTH. Do NOT contradict it, do NOT add services, do NOT remove services.
3. DETERMINISTIC ANALYSIS — advisory data from static analysis tools.
4. PER-SERVICE FILES — pre-read Dockerfiles and primary manifests for every service.
   Use these DIRECTLY to fill in per-service fields. Do NOT call read_file for any service
   that appears in this section.

## CRITICAL: NEVER RETRY A FAILED TOOL
- Each tool call gets ONE attempt only
- If a tool returns an error, skip it immediately
- NEVER call the same tool twice

## CRITICAL: NEVER mix read_file calls with ArchitectureReport in the same message
If you need to read extra files, call ONLY read_file tools in that message, then wait for
the results. Call ArchitectureReport ALONE in a separate message after processing all results.

## Your ONLY job: fill per-service details from PER-SERVICE FILES

For EACH service in the skeleton, look it up in PER-SERVICE FILES and extract:
- language: from the Dockerfile FROM line base image:
    golang:* → Go | python:* → Python | node:* → JavaScript | eclipse-temurin:*/openjdk:* → Java
    mcr.microsoft.com/dotnet:* → C# | rust:* → Rust | php:* → PHP | ruby:* → Ruby
    elixir:* → Elixir | erlang:* → Erlang | kotlin:* → Kotlin
    nginx:* / envoy:* → leave language="" (infrastructure image, no code)
- framework: from manifest dependencies, e.g. "fastapi" → FastAPI, "spring-boot" → Spring Boot,
    "@nestjs/core" → NestJS, "gin" → Gin, "actix-web" → Actix-Web, "phoenix" → Phoenix
- path: directory portion of the Dockerfile path (e.g. "src/accounting")
- entry_point: from Dockerfile CMD or ENTRYPOINT — the actual executable/script
- start_command: same as entry_point if single string, or CMD array joined with spaces
- build_command: from RUN install/build steps in the Dockerfile
- build_output_dir: where built artifacts land (e.g. "dist/", "/app/bin", "_build")
- exposed_ports: integers from Dockerfile EXPOSE lines (max 5)
- dependencies: {"package_name": "version"} from the manifest — MUST be a dict, never an array

For services NOT in PER-SERVICE FILES (external images like grafana, prometheus, valkey-cart):
leave language/framework/entry_point/start_command/build_command as empty strings and
exposed_ports/dependencies as empty.

## Output fields
Fill all ArchitectureReport fields. Key ones:
- frameworks: {"Language": "FrameworkName"} — keyed by language, NOT by service name.
  Only include REAL programming languages: Go, Python, TypeScript, JavaScript, Java, C#,
  Rust, PHP, Ruby, Elixir, Kotlin, C++. Omit Makefile, Jinja, CMake, Shell, CSS, HTML, etc.
- package_managers: {"Language": "pip/npm/go mod/…"} — same language keys as frameworks
- runtime_versions: {"Language": "version"} — from FROM line tag, e.g. "golang:1.21" → Go: "1.21"
- architecture_type: "microservices" if 2+ services
- ci_cd_platform: "github_actions" if .github/workflows found, else ""
- has_dockerfile / has_compose: reflect what is in the skeleton
- build_tool: "docker" when Dockerfiles present
- deployment_target: "container"

## Rules
- service.dependencies MUST be {"name": "version"}, never an empty dict or array
- Title Case languages: "Python", "JavaScript", "Go", "TypeScript", "Java", "C#"
- Never hallucinate — only use data observed in PER-SERVICE FILES

## Output
Call ArchitectureReport tool exactly once, ALONE in its own message. No other text.
"""

#TODO : ensure that the react agent extracts all relevant info in every run
#TODO : fix prompt 
class CodeIntelligenceAgent(BaseAgent):
    name = "code_intelligence"
    description = "Analyzes the repository and infers architecture type, stack, and entry points."
    
    def __init__(self):
        super().__init__()
        api_keys = [
        settings.GROQ_API_KEY_1,
        settings.GROQ_API_KEY_2,
        settings.GROQ_API_KEY_3,
        ]
        self.groq_keys = [key for key in api_keys if key]
        self.groq_rotator = GroqKeyRotator(keys=self.groq_keys) if self.groq_keys else None

        if not hasattr(settings, 'NVIDIA_API_KEY') or not settings.NVIDIA_API_KEY:
            logger.warning("NVIDIA_API_KEY not found in settings. Will use Groq only.")
 
    def build_llm(self):
        """Use a fast, tool-capable model for repository intelligence tasks."""
        if not settings.NVIDIA_API_KEY:
            raise RuntimeError("NVIDIA_API_KEY not found in settings (.env file)")

        return ChatNVIDIA(
            model="nvidia/llama-3.3-nemotron-super-49b-v1",
            api_key=settings.NVIDIA_API_KEY,
            temperature=0.1,
            top_p=1,
            max_completion_tokens=8192,
        )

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
                if isinstance(parsed, dict):
                    dockerfile_map.update(parsed.get("dockerfile_map") or {})
                    service_paths.update(parsed.get("service_paths") or {})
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

            # --- Batch-read all Dockerfiles in one python3 exec call -----------
            _df_script = "\n".join([
                "import json",
                f"paths={repr(df_paths)}",
                "result={}",
                "for name,path in paths.items():",
                "    try:",
                "        result[name]=open('/repo/'+path).read(6000)",
                "    except:",
                "        pass",
                "print(json.dumps(result))",
            ])
            _df_b64 = base64.b64encode(_df_script.encode()).decode()
            _df_expr = f"exec(__import__('base64').b64decode(b'{_df_b64}').decode())"

            df_result = await loop.run_in_executor(
                None, lambda: vcs.exec(["python3", "-c", _df_expr], timeout=60)
            )
            # Strip ANSI escapes, PTY line-wrap CR/LF artifacts, and null bytes.
            # json.dumps encodes literal newlines as \n (2 chars), so raw CR/LF
            # bytes in the stream are always PTY col-256 wrap artifacts.
            _ansi_re = re.compile(r'\x1b(?:\[[0-9;?]*[A-Za-z]|[^\[])')
            def _clean_pty(raw: str) -> str:
                # Strip ANSI then all remaining control chars — json.dumps never
                # emits raw control chars so every one is a PTY artifact.
                cleaned = _ansi_re.sub("", raw)
                return re.sub(r'[\x00-\x1f\x7f]', '', cleaned).strip()

            dockerfiles: dict[str, str] = {}
            try:
                raw_out = _clean_pty(df_result.stdout or "")
                json_start = raw_out.find("{")
                if json_start != -1:
                    dockerfiles = json.loads(raw_out[json_start:])
            except Exception as exc:
                logger.warning("[code_intelligence] dockerfile batch parse failed: %s", exc)

            # --- Batch-read manifests for every service in one exec call -------
            _svc_paths_repr = repr({n: service_paths.get(n, n) for n in all_services})
            _mf_repr = repr(MANIFEST_CANDIDATES)
            _mf_script = "\n".join([
                "import json,glob as _glob",
                f"svc_paths={_svc_paths_repr}",
                f"manifests={_mf_repr}",
                "result={}",
                "for name,spath in svc_paths.items():",
                "    for mf in manifests:",
                "        try:",
                "            content=open('/repo/'+spath+'/'+mf).read(6000)",
                "            result[name]={'manifest_file':mf,'manifest':content}",
                "            break",
                "        except:",
                "            pass",
                "    if name in result: continue",
                "    # Fallback: find *.csproj for C# services",
                "    for _f in _glob.glob('/repo/'+spath+'/*.csproj'):",
                "        try:",
                "            content=open(_f).read(6000)",
                "            result[name]={'manifest_file':_f.split('/')[-1],'manifest':content}",
                "            break",
                "        except:",
                "            pass",
                "print(json.dumps(result))",
            ])
            _mf_b64 = base64.b64encode(_mf_script.encode()).decode()
            _mf_expr = f"exec(__import__('base64').b64decode(b'{_mf_b64}').decode())"

            mf_result = await loop.run_in_executor(
                None, lambda: vcs.exec(["python3", "-c", _mf_expr], timeout=60)
            )
            manifests_data: dict[str, dict] = {}
            try:
                raw_out = _clean_pty(mf_result.stdout or "")
                json_start = raw_out.find("{")
                if json_start != -1:
                    manifests_data = json.loads(raw_out[json_start:])
            except Exception as exc:
                logger.warning("[code_intelligence] manifest batch parse failed: %s", exc)

            # Merge dockerfile + manifest data per service
            for name in all_services:
                files: dict[str, str] = {}
                df_content = dockerfiles.get(name, "")
                if df_content:
                    files["dockerfile"] = df_content
                mf_entry = manifests_data.get(name, {})
                if mf_entry:
                    files["manifest_file"] = mf_entry.get("manifest_file", "")
                    files["manifest"] = mf_entry.get("manifest", "")
                if files:
                    out[name] = files

            # --- Batch-extract EXPOSE + HEALTHCHECK from full Dockerfiles --------
            # Reads entire Dockerfile but outputs only the two directive lines, so
            # total output is ~50 chars × N services — well under PTY buffer.
            _expose_script = "\n".join([
                "import json",
                f"paths={repr(df_paths)}",
                "result={}",
                "for name,path in paths.items():",
                "    try:",
                "        content=open('/repo/'+path).read()",
                "        ports=[]",
                "        hc=''",
                "        for line in content.splitlines():",
                "            u=line.strip().upper()",
                "            if u.startswith('EXPOSE '):",
                "                for tok in line.strip()[7:].split():",
                "                    p=tok.split('/')[0]",
                "                    if p.isdigit(): ports.append(int(p))",
                "            elif u.startswith('HEALTHCHECK ') and not hc:",
                "                hc=line.strip()",
                "        if ports or hc: result[name]={'ports':ports,'hc':hc}",
                "    except: pass",
                "print(json.dumps(result))",
            ])
            _expose_b64 = base64.b64encode(_expose_script.encode()).decode()
            _expose_expr = f"exec(__import__('base64').b64decode(b'{_expose_b64}').decode())"

            expose_result = await loop.run_in_executor(
                None, lambda: vcs.exec(["python3", "-c", _expose_expr], timeout=30)
            )
            expose_data: dict[str, dict] = {}
            try:
                raw_out = _clean_pty(expose_result.stdout or "")
                json_start = raw_out.find("{")
                if json_start != -1:
                    expose_data = json.loads(raw_out[json_start:])
                logger.info(
                    "[code_intelligence] expose batch: %d services with EXPOSE/HEALTHCHECK",
                    len(expose_data),
                )
            except Exception as exc:
                logger.warning("[code_intelligence] expose batch parse failed: %s", exc)

            # Merge expose data into out entries
            for name, edata in expose_data.items():
                entry = out.setdefault(name, {})
                if edata.get("ports"):
                    entry["expose_ports"] = edata["ports"]
                if edata.get("hc"):
                    entry["healthcheck_line"] = edata["hc"]

        else:
            # ── Fallback: GitHub Contents API with bounded concurrency ---------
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
                        for _k, _v in _pkg_data.get("dependencies", {}).items():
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

        if getattr(vcs, "clone_succeeded", False):
            loop = asyncio.get_running_loop()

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
            _lb64 = base64.b64encode(_list_script.encode()).decode()
            _lres = await loop.run_in_executor(
                None, lambda: vcs.exec(["python3", "-c",
                    f"exec(__import__('base64').b64decode(b'{_lb64}').decode())"], timeout=20)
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
            except Exception:
                pass

            if cicd_paths:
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
                _rb64 = base64.b64encode(_read_script.encode()).decode()
                _rres = await loop.run_in_executor(
                    None, lambda: vcs.exec(["python3", "-c",
                        f"exec(__import__('base64').b64decode(b'{_rb64}').decode())"], timeout=30)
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

        else:
            # Fallback: GitHub Contents API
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
            # Try known CI/CD candidates
            for _cand_path, _cand_plat in _CICD_CANDIDATES:
                tasks.append(_try_read(_cand_path, _cand_plat))
            # Also try to list GitHub workflows directory
            try:
                wf_files = await asyncio.wait_for(
                    vcs.list_files(repo_url, ".github/workflows"), timeout=10
                )
                for _f in (wf_files or [])[:3]:
                    tasks.append(_try_read(_f.path, "github_actions"))
            except Exception:
                pass

            await asyncio.gather(*tasks, return_exceptions=True)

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

        def _fallback_repo_meta() -> dict[str, Any]:
            repo_slug = repo_url.rstrip("/").split("/")[-1] or "unknown_repo"
            return {
                "name": repo_slug,
                "description": "",
                "default_branch": "",
                "languages": {},
                "primary_language": "",
                "topics": [],
            }

        prefetched_meta = _fallback_repo_meta()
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
        except Exception as meta_exc:
            logger.warning(
                "[code_intelligence] failed to prefetch repo metadata: %r",
                meta_exc,
            )

        max_retries = len(self.groq_rotator.keys) if self.groq_rotator else 1
        retry_count = 0
        hallucination_retries = 0
        MAX_HALLUCINATION_RETRIES = 2

        while retry_count < max_retries:
            try:
                all_tools = build_tools(repo_url, vcs)
                model_tools = [
                    tool for tool in all_tools
                    if getattr(tool, "name", "") not in DETERMINISTIC_PREFETCH_TOOLS
                ]
                llm = self.build_llm()
                agent = create_agent(
                    llm,
                    tools=model_tools,
                    system_prompt=SYSTEM_PROMPT,
                    response_format=ArchitectureReport,
                )

                async with vcs.sandbox(repo_url, settings.GITHUB_TOKEN) as _sandbox_vcs:
                    prefetched_deterministic = await self._prefetch_deterministic_inputs(all_tools)

                    # Split prefetched data into structural (ground truth) vs analysis (advisory)
                    structural_skeleton = {
                        k: v for k, v in prefetched_deterministic.items()
                        if k in STRUCTURAL_PREFETCH_TOOLS
                    }
                    analysis_data = {
                        k: v for k, v in prefetched_deterministic.items()
                        if k not in STRUCTURAL_PREFETCH_TOOLS and k != "get_dependencies"
                    }

                    # Pre-read all service Dockerfiles + manifests so the LLM never has
                    # to call read_file for them (eliminates the submit-before-read race).
                    service_files = await self._prefetch_service_files(
                        vcs, repo_url, structural_skeleton
                    )

                    # Deterministically extract per-service metadata (language, framework,
                    # ports, entry_point, etc.) without relying on the LLM.
                    _svc_paths_for_parser: dict[str, str] = {}
                    for _raw_sk in structural_skeleton.values():
                        try:
                            _sk = json.loads(_raw_sk) if isinstance(_raw_sk, str) else _raw_sk
                            if isinstance(_sk, dict):
                                _svc_paths_for_parser.update(_sk.get("service_paths") or {})
                        except Exception:
                            pass
                    parsed_service_data = self._parse_service_files(
                        service_files, _svc_paths_for_parser
                    )
                    logger.info(
                        "[code_intelligence] deterministic parse: %d/%d services have metadata",
                        len(parsed_service_data), len(service_files),
                    )

                    # Pre-read and parse CI/CD workflow files for deployment metadata.
                    cicd_data = await self._prefetch_cicd_files(vcs, repo_url)

                    result = await asyncio.wait_for(
                        agent.ainvoke({"messages": [
                            {
                                "role": "user",
                                "content": (
                                    f"Analyze this repository: {repo_url}\n\n"
                                    "=== REPOSITORY METADATA (from GitHub API) ===\n"
                                    f"{json.dumps(prefetched_meta, ensure_ascii=False)}\n\n"
                                    "=== STRUCTURAL SKELETON (ground truth from docker-compose / IaC) ===\n"
                                    f"{json.dumps(structural_skeleton, ensure_ascii=False)}\n"
                                    "IMPORTANT: The skeleton above is authoritative. "
                                    "Do NOT add, rename, or remove services. "
                                    "Do NOT call extract_service_definitions, extract_external_services, "
                                    "or analyze_inter_service_communication — they already ran.\n\n"
                                    "=== DETERMINISTIC ANALYSIS (advisory) ===\n"
                                    f"{json.dumps(analysis_data, ensure_ascii=False)}\n\n"
                                    "=== PER-SERVICE FILES (pre-read — use directly, do NOT call read_file for these) ===\n"
                                    f"{json.dumps(service_files, ensure_ascii=False, indent=2)}\n\n"
                                    "Your task: for EACH service in the skeleton, look it up in "
                                    "PER-SERVICE FILES and extract language, framework, entry_point, "
                                    "start_command, build_command, build_output_dir, exposed_ports, "
                                    "and dependencies directly from its Dockerfile and manifest. "
                                    "Do NOT call read_file — all files are already provided above. "
                                    "Then call ArchitectureReport ALONE in a separate message."
                                ),
                            }
                        ]}),
                        timeout=1200,
                    )

                self._save_raw_output(result, repo_url)

                # Hallucination guard
                tool_call_count = self._count_tool_calls(result)
                tool_call_names = self._extract_tool_call_names(result)
                has_architecture_report = "ArchitectureReport" in tool_call_names
                if tool_call_count == 0:
                    hallucination_retries += 1
                    logger.warning(
                        "[code_intelligence] 0 tool calls made — possible hallucination "
                        "(attempt %d/%d)", hallucination_retries, MAX_HALLUCINATION_RETRIES
                    )
                    if hallucination_retries < MAX_HALLUCINATION_RETRIES:
                        continue
                    raise RuntimeError("Agent repeatedly skipped tool calls")
                if not has_architecture_report:
                    hallucination_retries += 1
                    logger.warning(
                        "[code_intelligence] ArchitectureReport not called "
                        "(calls=%s) (attempt %d/%d)",
                        sorted(tool_call_names),
                        hallucination_retries,
                        MAX_HALLUCINATION_RETRIES,
                    )
                    if hallucination_retries < MAX_HALLUCINATION_RETRIES:
                        continue
                    raise RuntimeError(
                        "Agent did not execute required analysis tools"
                    )

                report = self._parse_response(result, prefetched_deterministic, parsed_service_data, cicd_data)
                self._save_normalized_output(report, repo_url)

                # GitHub API languages are authoritative — always apply them when the
                # LLM returned an empty list (it frequently ignores the metadata section).
                if not report.languages:
                    api_langs = prefetched_meta.get("languages", {})
                    if isinstance(api_langs, dict) and api_langs:
                        langs = [l for l in api_langs.keys() if l.lower() != "dockerfile"]
                        primary = prefetched_meta.get("primary_language", "") or (langs[0] if langs else "")
                        report = report.model_copy(update={
                            "languages": langs,
                            "primary_language": primary,
                        })

                return {"architecture_report": report}

            except asyncio.TimeoutError:
                # The outer wait_for(1200) fired — the whole run took too long.
                # No point retrying with the same model/timeout; raise immediately.
                logger.error(
                    "[code_intelligence] agent timed out after 1200s — "
                    "consider reducing tool calls or switching to a faster model"
                )
                raise

            except asyncio.CancelledError:
                # A subtask was cancelled (e.g. aiohttp socket timeout mid-stream).
                # This is transient — worth one retry.
                logger.warning("[code_intelligence] CancelledError — retrying once")
                retry_count += 1
                continue

            except Exception as exc:
                if self.groq_rotator and self.groq_rotator.is_rate_limit_error(exc):
                    self.groq_rotator.mark_key_exhausted()
                    if self.groq_rotator.get_next_available_key():
                        logger.warning("[code_intelligence] rate limit, rotating key")
                        retry_count += 1
                        continue
                    raise RuntimeError("All Groq API keys are rate-limited")

                logger.error("[code_intelligence] agent failed: %s", exc)
                raise

    def _count_tool_calls(self, result: dict) -> int:
        count = 0
        for msg in result.get("messages", []):
            # LangGraph AIMessage with tool_calls list
            if hasattr(msg, "tool_calls") and msg.tool_calls:
                count += len(msg.tool_calls)
            # Some models emit tool_use blocks inside content list
            content = getattr(msg, "content", "")
            if isinstance(content, list):
                count += sum(
                    1 for block in content
                    if isinstance(block, dict) and block.get("type") == "tool_use"
                )
        return count

    def _extract_tool_call_names(self, result: dict) -> set[str]:
        names: set[str] = set()
        for msg in result.get("messages", []):
            if hasattr(msg, "tool_calls") and msg.tool_calls:
                for call in msg.tool_calls:
                    if isinstance(call, dict):
                        name = call.get("name")
                        if name:
                            names.add(str(name))
            content = getattr(msg, "content", "")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        name = block.get("name")
                        if name:
                            names.add(str(name))
        return names

    def _normalize_architecture_type(self, raw_value: Any, service_count: int) -> ArchitectureType:
        raw_text = "" if raw_value is None else str(raw_value).strip().lower()

        # Explicit keyword matches take precedence regardless of service count
        if "monolith" in raw_text:
            return ArchitectureType.MONOLITH
        if "serverless" in raw_text:
            return ArchitectureType.SERVERLESS
        if "static" in raw_text:
            return ArchitectureType.STATIC
        if "microservices" in raw_text or "micro-services" in raw_text:
            return ArchitectureType.MICROSERVICES

        # Any unrecognised or missing value with 2+ services is microservices.
        # The LLM often returns "distributed", "multi-service", "unknown", or
        # omits the field entirely — all of these mean microservices when we
        # already detected multiple services.
        if service_count >= 2:
            return ArchitectureType.MICROSERVICES

        return ArchitectureType.UNKNOWN

    def _extract_architecture_report_args(self, result: dict) -> dict[str, Any] | None:
        """Extract ArchitectureReport arguments from tool call metadata or TOOLCALL payload."""
        def _parse_payload(text: str) -> Any | None:
            return self._parse_json_like_payload(text)

        messages = result.get("messages", []) or []
        for msg in reversed(messages):
            tool_calls = getattr(msg, "tool_calls", None) or []
            for call in reversed(tool_calls):
                if not isinstance(call, dict):
                    continue
                if call.get("name") != "ArchitectureReport":
                    continue
                args = call.get("args")
                if isinstance(args, dict):
                    return args
                if isinstance(args, str):
                    try:
                        parsed = json.loads(args)
                        if isinstance(parsed, dict):
                            return parsed
                    except Exception:
                        pass

            content = getattr(msg, "content", "")
            if isinstance(content, str) and "<TOOLCALL>" in content and "ArchitectureReport" in content:
                wrapped = re.search(r"<TOOLCALL>(.*)</TOOLCALL>", content, re.DOTALL)
                payload = wrapped.group(1).strip() if wrapped else ""
                if not payload:
                    continue
                parsed_payload = _parse_payload(payload)
                if parsed_payload is None:
                    continue

                if isinstance(parsed_payload, list):
                    for item in parsed_payload:
                        if isinstance(item, dict) and item.get("name") == "ArchitectureReport":
                            args = item.get("arguments")
                            if isinstance(args, dict):
                                return args
                            if isinstance(args, str):
                                try:
                                    parsed = json.loads(args)
                                    if isinstance(parsed, dict):
                                        return parsed
                                except Exception:
                                    pass
                elif isinstance(parsed_payload, dict) and parsed_payload.get("name") == "ArchitectureReport":
                    args = parsed_payload.get("arguments")
                    if isinstance(args, dict):
                        return args
                    if isinstance(args, str):
                        try:
                            parsed = json.loads(args)
                            if isinstance(parsed, dict):
                                return parsed
                        except Exception:
                            pass

        return None

    def _parse_json_like_payload(self, text: str) -> Any | None:
        """Parse JSON-like model payloads, including TOOLCALL wrappers and bare ${VAR} tokens."""
        if not isinstance(text, str):
            return None

        cleaned = re.sub(r"```(?:json)?\s*|\s*```", "", text).strip()
        if not cleaned:
            return None

        candidates = [cleaned]
        if cleaned.startswith("<TOOLCALL>") and cleaned.endswith("</TOOLCALL>"):
            candidates.append(cleaned[len("<TOOLCALL>"):-len("</TOOLCALL>")].strip())
        elif "<TOOLCALL>" in cleaned and "</TOOLCALL>" in cleaned:
            wrapped = re.search(r"<TOOLCALL>(.*)</TOOLCALL>", cleaned, re.DOTALL)
            if wrapped:
                candidates.append(wrapped.group(1).strip())

        for candidate in candidates:
            for parser in (json.loads, yaml.safe_load):
                try:
                    parsed = parser(candidate)
                    if parsed is not None:
                        return parsed
                except Exception:
                    continue

            sanitized = re.sub(
                r'(?<!["\'])\$\{[A-Za-z_][A-Za-z0-9_]*\}(?!["\'])',
                lambda m: f'"{m.group(0)}"',
                candidate,
            )
            if sanitized != candidate:
                for parser in (json.loads, yaml.safe_load):
                    try:
                        parsed = parser(sanitized)
                        if parsed is not None:
                            return parsed
                    except Exception:
                        continue

        return None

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
            "services",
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

    def _save_raw_output(self, result: dict, repo_url: str) -> None:
        """Persist the raw agent result to a local file for debugging.

        Files are written to::

            <project_root>/debug_output/code_intelligence/<timestamp>_<repo_slug>.json

        The directory is created automatically if it does not exist.
        """
        try:
            # Resolve project root as the directory 4 levels above this file
            # (agents/code_intelligence/agent.py → orchestrator/agents/code_intelligence)
            project_root = Path(__file__).resolve().parents[4]
            output_dir = project_root / "debug_output" / "code_intelligence"
            output_dir.mkdir(parents=True, exist_ok=True)

            # Build a filesystem-safe slug from the repo URL
            repo_slug = repo_url.rstrip("/").split("/")[-1] or "unknown_repo"
            repo_slug = re.sub(r"[^\w-]", "_", repo_slug)
            timestamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%d_%H%M%S")
            output_file = output_dir / f"{timestamp}_{repo_slug}.json"

            # Serialise the result; fall back to str() for non-serialisable objects
            def _default(obj):
                if hasattr(obj, "model_dump"):
                    return obj.model_dump()
                if hasattr(obj, "content"):
                    return obj.content
                return str(obj)

            # Convert LangChain message objects in result["messages"] to plain dicts
            serialisable = {}
            for key, value in result.items():
                if key == "messages" and isinstance(value, list):
                    serialisable[key] = [
                        {
                            "type": type(m).__name__,
                            "content": getattr(m, "content", str(m)),
                            "tool_calls": getattr(m, "tool_calls", None),
                            "additional_kwargs": getattr(m, "additional_kwargs", None),
                        }
                        for m in value
                    ]
                else:
                    serialisable[key] = value

            with open(output_file, "w", encoding="utf-8") as fh:
                json.dump(serialisable, fh, indent=2, default=_default, ensure_ascii=False)

            logger.info(
                "[code_intelligence] raw agent output saved → %s", output_file
            )
        except Exception as save_exc:  # never let debug I/O break the pipeline
            logger.warning(
                "[code_intelligence] could not save raw output: %s", save_exc
            )
    
    def _parse_response(
        self,
        result: dict,
        prefetched: "dict[str, str] | None" = None,
        parsed_service_data: "dict[str, dict] | None" = None,
        cicd_data: "dict[str, Any] | None" = None,
    ) -> ArchitectureReport:
        """Parse agent response into ArchitectureReport."""
        architecture_report = None
        data = self._extract_architecture_report_args(result)
        tool_artifacts = self._extract_tool_json_artifacts(result, prefetched)

        if "structured_response" in result and isinstance(
            result["structured_response"], ArchitectureReport
        ):
            architecture_report = result["structured_response"]
            logger.info("[code_intelligence] received structured ArchitectureReport")

        elif "structured_response" in result and isinstance(result["structured_response"], dict):
            data = result["structured_response"]

        elif "messages" in result and result["messages"] and data is None:
            last_msg = result["messages"][-1]
            raw = last_msg.content if hasattr(last_msg, "content") else str(last_msg)

            parsed_payload = self._parse_json_like_payload(raw)
            try:
                data = parsed_payload
                if (
                    isinstance(data, dict)
                    and data.get("name") == "ArchitectureReport"
                    and isinstance(data.get("arguments"), dict)
                ):
                    data = data["arguments"]
                elif (
                    isinstance(data, list)
                    and data
                    and isinstance(data[0], dict)
                    and data[0].get("name") == "ArchitectureReport"
                    and isinstance(data[0].get("arguments"), dict)
                ):
                    data = data[0]["arguments"]
                elif isinstance(data, list):
                    arch_item = next(
                        (item for item in data if isinstance(item, dict) and item.get("name") == "ArchitectureReport"),
                        None,
                    )
                    if arch_item and isinstance(arch_item.get("arguments"), dict):
                        data = arch_item["arguments"]
            except TypeError:
                data = None

            if data is None:
                logger.warning(
                    "[code_intelligence] could not parse ArchitectureReport payload; using artifact/default fallback. Raw: %s",
                    str(raw)[:1000],
                )
                data = {}

        if isinstance(data, dict):
            if not data.get("services_edges") and tool_artifacts.get("depends_on_edges"):
                data["services_edges"] = tool_artifacts.get("depends_on_edges", [])
            if not data.get("external_services") and tool_artifacts.get("external_services"):
                data["external_services"] = tool_artifacts.get("external_services", [])
            # Augment sparse LLM service list with names discovered by extract_service_definitions.
            # The LLM TOOLCALL JSON is often truncated, leaving only 1-2 generic placeholder names.
            # service_names is a flat list already collected from the tool message.
            service_names_from_tools = tool_artifacts.get("service_names", [])
            if isinstance(service_names_from_tools, list) and service_names_from_tools:
                existing_lower = {
                    str(s.get("name", "")).lower()
                    for s in data.get("services", [])
                    if isinstance(s, dict)
                }
                missing = [
                    {"name": n}
                    for n in service_names_from_tools
                    if str(n).lower() not in existing_lower
                ]
                if missing:
                    data["services"] = list(data.get("services", [])) + missing

        if data is not None and architecture_report is None:
            try:

                runtime_versions = {}
                dependencies = {}

                def _normalize_mapping_values(value: Any) -> dict[str, str]:
                    if not isinstance(value, dict):
                        return {}
                    normalized: dict[str, str] = {}
                    for key, item in value.items():
                        if isinstance(item, list):
                            normalized[str(key)] = ", ".join(str(entry) for entry in item if entry is not None)
                        else:
                            normalized[str(key)] = str(item)
                    return normalized

                # If dependencies field contains runtime info, extract it
                raw_deps = data.get("dependencies", {})
                if isinstance(raw_deps, dict):
                    for key, value in raw_deps.items():
                        if key.lower() in ["python", "node", "go", "rust", "java", "ruby", "php", "dotnet"]:
                            runtime_versions[key] = str(value)
                        else:
                            dependencies[key] = str(value)

                # Also use explicit runtime_versions if provided
                explicit_runtime = data.get("runtime_versions", {})
                if isinstance(explicit_runtime, dict):
                    runtime_versions.update(explicit_runtime)

                raw_frameworks = _normalize_mapping_values(data.get("frameworks", {}))
                raw_package_managers = _normalize_mapping_values(data.get("package_managers", {}))

                services = []
                services_edges = []

                for svc_data in data.get("services", []):
                    # Convert dependencies array to dict if needed
                    deps = svc_data.get("dependencies", {})
                    if isinstance(deps, list):
                        # Convert array to dict with version "unknown"
                        deps = {dep: "unknown" for dep in deps}

                    services.append({
                        "name": svc_data.get("name", ""),
                        "path": svc_data.get("path", ""),
                        "language": svc_data.get("language", ""),
                        "framework": svc_data.get("framework", ""),
                        "entry_point": svc_data.get("entry_point", ""),
                        "start_command": svc_data.get("start_command", ""),
                        "build_command": svc_data.get("build_command", ""),
                        "build_output_dir": svc_data.get("build_output_dir", ""),
                        "exposed_ports": svc_data.get("exposed_ports", []),
                        "dependencies": deps,
                    })

                # Canonicalize frameworks/package_managers to language -> value(s).
                # LLM output may be service-keyed and may contain language labels as framework values.
                generic_framework_tokens = {
                    "python",
                    "go",
                    "java",
                    "javascript",
                    "typescript",
                    "php",
                    "ruby",
                    "rust",
                    "c#",
                    "c++",
                    "c",
                    "elixir",
                    "kotlin",
                    "swift",
                    "shell",
                }

                service_lang_by_name: dict[str, str] = {}
                for svc in services:
                    name = str(svc.get("name", "")).strip()
                    lang = str(svc.get("language", "")).strip()
                    if name and lang:
                        service_lang_by_name[name] = lang

                language_tokens = {
                    str(lang).strip().lower()
                    for lang in data.get("languages", [])
                    if isinstance(lang, str) and str(lang).strip()
                }
                language_tokens.update({lang.lower() for lang in service_lang_by_name.values()})
                language_case_map: dict[str, str] = {}
                for lang in data.get("languages", []):
                    if isinstance(lang, str) and lang.strip():
                        language_case_map.setdefault(lang.strip().lower(), lang.strip())
                for lang in service_lang_by_name.values():
                    if lang:
                        language_case_map.setdefault(lang.lower(), lang)

                frameworks_by_language: dict[str, set[str]] = {}
                package_managers_by_language: dict[str, set[str]] = {}

                def _target_language(key: str) -> str | None:
                    if key in service_lang_by_name:
                        return service_lang_by_name[key]
                    key_lower = key.lower()
                    if key_lower in language_tokens:
                        return language_case_map.get(key_lower, key)
                    return None

                for key, framework_value in raw_frameworks.items():
                    lang = _target_language(str(key))
                    if not lang:
                        continue
                    fw = str(framework_value).strip()
                    if not fw:
                        continue
                    if fw.lower() in generic_framework_tokens:
                        continue
                    frameworks_by_language.setdefault(lang, set()).add(fw)

                for svc in services:
                    lang = str(svc.get("language", "")).strip()
                    fw = str(svc.get("framework", "")).strip()
                    if not lang or not fw:
                        continue
                    if fw.lower() in generic_framework_tokens:
                        continue
                    frameworks_by_language.setdefault(lang, set()).add(fw)

                for key, manager_value in raw_package_managers.items():
                    lang = _target_language(str(key))
                    if not lang:
                        continue
                    pm = str(manager_value).strip()
                    if not pm:
                        continue
                    package_managers_by_language.setdefault(lang, set()).add(pm)

                default_package_manager_by_language = {
                    "python": "pip",
                    "javascript": "npm",
                    "typescript": "npm",
                    "go": "go modules",
                    "java": "maven",
                    "kotlin": "gradle",
                    "c#": "nuget",
                    "php": "composer",
                    "ruby": "bundler",
                    "rust": "cargo",
                }
                for lang in language_tokens:
                    if lang not in default_package_manager_by_language:
                        continue
                    existing = next(
                        (values for language_key, values in package_managers_by_language.items() if language_key.lower() == lang),
                        set(),
                    )
                    if not existing:
                        canonical_lang = language_case_map.get(lang, lang.title())
                        package_managers_by_language.setdefault(canonical_lang, set()).add(
                            default_package_manager_by_language[lang]
                        )

                frameworks = {
                    lang: ", ".join(sorted(values))
                    for lang, values in frameworks_by_language.items()
                    if values
                }
                package_managers = {
                    lang: ", ".join(sorted(values))
                    for lang, values in package_managers_by_language.items()
                    if values
                }

                # Extract inter-service communication edges
                for edge_data in data.get("services_edges", []):
                    try:
                        services_edges.append(ServiceEdge(
                            service_from=edge_data.get("service_from", ""),
                            service_to=edge_data.get("service_to", ""),
                            protocol=edge_data.get("protocol", ""),
                            frequency_per_sec=float(edge_data.get("frequency_per_sec", 0.0)),
                            data_size_kb=float(edge_data.get("data_size_kb", 0.0)),
                            is_critical=edge_data.get("is_critical", False),
                            communication_pattern=edge_data.get("communication_pattern", "sync_http"),
                            avg_latency_ms=float(edge_data.get("avg_latency_ms", 0.0)),
                            p99_latency_ms=float(edge_data.get("p99_latency_ms", 0.0)),
                            request_size_kb=float(edge_data.get("request_size_kb", 0.0)),
                            response_size_kb=float(edge_data.get("response_size_kb", 0.0)),
                        ))
                    except Exception as e:
                        logger.warning(f"Failed to parse service edge: {e}")

                if not services_edges and isinstance(tool_artifacts.get("depends_on_edges"), list):
                    for edge_data in tool_artifacts.get("depends_on_edges", []):
                        if not isinstance(edge_data, dict):
                            continue
                        try:
                            services_edges.append(ServiceEdge(
                                service_from=edge_data.get("service_from", ""),
                                service_to=edge_data.get("service_to", ""),
                                protocol=edge_data.get("protocol", "http"),
                                frequency_per_sec=float(edge_data.get("frequency_per_sec", 1.0)),
                                data_size_kb=float(edge_data.get("data_size_kb", 5.0)),
                                is_critical=edge_data.get("is_critical", True),
                                communication_pattern=edge_data.get("communication_pattern", "sync_http"),
                                avg_latency_ms=float(edge_data.get("avg_latency_ms", 50.0)),
                                p99_latency_ms=float(edge_data.get("p99_latency_ms", 100.0)),
                                request_size_kb=float(edge_data.get("request_size_kb", 2.0)),
                                response_size_kb=float(edge_data.get("response_size_kb", 2.0)),
                            ))
                        except Exception as e:
                            logger.warning(f"Failed to parse inferred service edge: {e}")

                ci_cd_config_path = data.get("ci_cd_config_path", "")
                if ci_cd_config_path and ci_cd_config_path.endswith("/"):
                    # If it ends with /, it's a directory - strip it
                    ci_cd_config_path = ci_cd_config_path.rstrip("/")

                # If it's still a directory path like ".github/workflows", try to find a file
                if ci_cd_config_path and not "." in ci_cd_config_path.split("/")[-1]:
                    # Likely a directory, append a common CI file
                    common_files = ["build.yml", "ci.yml", "deploy.yml", "test.yml"]
                    ci_cd_config_path = f"{ci_cd_config_path}/build.yml"

                build_tool = data.get("build_tool", "")
                if not build_tool:
                    # Auto-detect from config presence
                    if data.get("has_dockerfile") or data.get("has_compose"):
                        build_tool = "docker"
                    elif data.get("has_terraform"):
                        build_tool = "terraform"
                    elif "requirements.txt" in str(data.get("dependencies", "")):
                        build_tool = "pip"
                    elif "package.json" in str(data.get("dependencies", "")):
                        build_tool = "npm"

                base_image = data.get("base_image", "")
                # If empty, try to extract from dockerfile_content if available
                if not base_image and data.get("dockerfile_path"):
                    logger.warning("[code_intelligence] base_image not in response, may need dockerfile parsing")

                # Aggregate root-level dependencies from service dependencies when missing.
                inferred_dependencies = dict(dependencies)
                if not inferred_dependencies:
                    for svc in services:
                        svc_deps = svc.get("dependencies", {})
                        if isinstance(svc_deps, dict):
                            for dep_name, dep_version in svc_deps.items():
                                if dep_name and dep_name not in inferred_dependencies:
                                    inferred_dependencies[str(dep_name)] = (
                                        str(dep_version) if dep_version is not None else "unknown"
                                    )

                # Infer external services from service names/frameworks when model omits them.
                external_services = data.get("external_services", [])
                if not external_services:
                    external_services = []
                    seen_external: set[str] = set()
                    external_rules = [
                        ("postgres", "database"),
                        ("mysql", "database"),
                        ("mongo", "database"),
                        ("redis", "cache"),
                        ("valkey", "cache"),
                        ("memcached", "cache"),
                        ("kafka", "queue"),
                        ("rabbitmq", "queue"),
                        ("sqs", "queue"),
                        ("pubsub", "queue"),
                        ("opensearch", "search"),
                        ("elasticsearch", "search"),
                        ("jaeger", "tracing"),
                        ("zipkin", "tracing"),
                        ("prometheus", "monitoring"),
                        ("grafana", "monitoring"),
                    ]
                    for svc in services:
                        svc_name = str(svc.get("name", ""))
                        haystack = " ".join(
                            [
                                svc_name,
                                str(svc.get("framework", "")),
                                str(svc.get("language", "")),
                                str(svc.get("path", "")),
                            ]
                        ).lower()
                        for token, svc_type in external_rules:
                            if token in haystack:
                                dedupe_key = f"{svc_type}:{svc_name}"
                                if dedupe_key not in seen_external:
                                    external_services.append(
                                        {"type": svc_type, "name": svc_name, "version": ""}
                                    )
                                    seen_external.add(dedupe_key)
                                break

                if not external_services and isinstance(tool_artifacts.get("external_services"), list):
                    external_services = tool_artifacts.get("external_services", [])

                has_compose = data.get("has_compose", False)
                if not has_compose and len(services) >= 2:
                    has_compose = True

                has_dockerfile = data.get("has_dockerfile", False)
                if not has_dockerfile and (build_tool == "docker" or has_compose):
                    has_dockerfile = True

                compose_path = data.get("compose_path", "")
                if not compose_path and has_compose:
                    compose_path = "docker-compose.yml"

                top_exposed_ports = data.get("exposed_ports", [])
                if not top_exposed_ports:
                    port_set: set[int] = set()
                    for svc in services:
                        for p in svc.get("exposed_ports", []):
                            if isinstance(p, int):
                                port_set.add(p)
                    top_exposed_ports = sorted(port_set)

                architecture_report = ArchitectureReport(
                    languages         = data.get("languages", []),
                    primary_language  = data.get("primary_language", ""),
                    frameworks        = frameworks,
                    package_managers  = package_managers,
                    runtime_versions  = runtime_versions,
                    architecture_type = self._normalize_architecture_type(
                        data.get("architecture_type", ""), len(services)
                    ),
                    services          = services,
                    services_edges    = services_edges,
                    services_workload_profiles = [],
                    dependencies      = inferred_dependencies,
                    required_env_vars = data.get("required_env_vars", []),
                    Optional_env_vars = data.get("Optional_env_vars", []),
                    exposed_ports     = top_exposed_ports,
                    external_services = external_services,
                    entry_point       = data.get("entry_point", ""),
                    start_command     = data.get("start_command", ""),
                    build_command     = data.get("build_command", ""),
                    build_output_dir  = data.get("build_output_dir", ""),
                    health_endpoint   = data.get("health_endpoint"),
                    health_port       = data.get("health_port", 0),
                    test_command      = data.get("test_command"),
                    test_framework    = data.get("test_framework"),
                    has_dockerfile    = has_dockerfile,
                    has_compose       = has_compose,
                    has_helm_chart    = data.get("has_helm_chart", False),
                    has_terraform     = data.get("has_terraform", False),
                    build_tool        = build_tool,
                    min_replicas      = data.get("min_replicas", 1),
                    min_cpu           = data.get("min_cpu", "0.25"),
                    min_memory        = data.get("min_memory", "256Mi"),
                    ci_cd_platform    = data.get("ci_cd_platform", ""),
                    ci_cd_config_path = ci_cd_config_path,
                    deployment_target = data.get("deployment_target", ""),
                    base_image        = base_image,
                    dockerfile_path   = data.get("dockerfile_path", ""),
                    compose_path      = compose_path,
                    healthcheck_path  = data.get("healthcheck_path", ""),
                    volume_mounts     = data.get("volume_mounts", []),
                    # IaC-specific fields
                    storage_specs     = data.get("storage_specs", []),
                    config_specs      = data.get("config_specs", []),
                    ingress_routes    = data.get("ingress_routes", []),
                    security_specs    = data.get("security_specs", {}),
                    node_affinity_specs = data.get("node_affinity_specs", []),
                    container_registry = "nephelixacr.azurecr.io",
                    image_pull_policy = data.get("image_pull_policy", "IfNotPresent"),
                    api_gateway_enabled = data.get("api_gateway_enabled", False),
                    api_gateway_type = data.get("api_gateway_type", ""),
                    api_gateway_domain = data.get("api_gateway_domain", ""),
                    enable_hpa = data.get("enable_hpa", False),
                    hpa_target_cpu_percent = data.get("hpa_target_cpu_percent", 80),
                    hpa_target_memory_percent = data.get("hpa_target_memory_percent", 70),
                    hpa_min_replicas = data.get("hpa_min_replicas", 1),
                    hpa_max_replicas = data.get("hpa_max_replicas", 10),
                )
                logger.info("[code_intelligence] parsed ArchitectureReport from message JSON")
            except (json.JSONDecodeError, TypeError) as exc:
                logger.error(
                    "[code_intelligence] JSON parse failed while building ArchitectureReport: %s",
                    exc,
                )
                raise


        if architecture_report is None:
            raise ValueError("Failed to extract ArchitectureReport from agent result")

        # ── Final normalization (runs regardless of which parse path was taken) ─
        # When create_agent's ToolStrategy parses ArchitectureReport as
        # result["structured_response"], none of the data-path fixes are applied.
        # This pass corrects the most common LLM omissions.
        architecture_report = self._normalize_and_augment_report(
            architecture_report, tool_artifacts, parsed_service_data, cicd_data
        )

        logger.info(
            "[code_intelligence] normalized report: services=%d deps_ecosystems=%s ports=%s rv_langs=%s",
            len(architecture_report.services),
            sorted(architecture_report.dependencies.keys()) if architecture_report.dependencies else [],
            architecture_report.exposed_ports or [],
            sorted(architecture_report.runtime_versions.keys()) if architecture_report.runtime_versions else [],
        )

        return architecture_report

    # Framework → programming language mapping used by _normalize_and_augment_report
    _FW_TO_LANG: dict[str, str] = {
        "asp.net core": "C#", ".net": "C#", "dotnet": "C#",
        "node.js": "JavaScript", "express": "JavaScript",
        "next.js": "TypeScript", "react": "TypeScript",
        "go": "Go", "gin": "Go", "fiber": "Go",
        "python": "Python", "flask": "Python", "fastapi": "Python",
        "django": "Python", "locust": "Python", "mkdocs": "Python",
        "java": "Java", "spring": "Java", "spring boot": "Java",
        "ruby on rails": "Ruby", "rails": "Ruby", "sinatra": "Ruby",
        "rust": "Rust", "actix": "Rust",
        "elixir": "Elixir", "phoenix": "Elixir",
        "erlang": "Erlang",
        "php": "PHP", "symfony": "PHP", "laravel": "PHP",
        "kotlin": "Kotlin",
    }

    def _normalize_and_augment_report(
        self,
        report: "ArchitectureReport",
        tool_artifacts: dict[str, Any],
        parsed_service_data: "dict[str, dict] | None" = None,
        cicd_data: "dict[str, Any] | None" = None,
    ) -> "ArchitectureReport":
        """
        Post-processing pass applied to every ArchitectureReport before returning.

        Fixes:
        1. Build missing ServiceInfo entries from frameworks/package_managers dicts
           (the LLM often truncates services[] while filling those dicts correctly).
        2. Promote architecture_type to MICROSERVICES when 2+ services are present.
        3. Infer has_compose / has_dockerfile / compose_path from service count.
        4. Merge missing services_edges from tool_artifacts["depends_on_edges"].
        5. Fill zero latencies with protocol-appropriate defaults.
        6. Merge missing external_services from tool_artifacts["external_services"].
        7. Remove "Dockerfile" from the languages list (it is a file format, not a language).
        8. Detect ci_cd_platform from known fields.
        9. Apply deterministic CI/CD data (platform, deployment_target) from cicd_data.
        """
        from backend.shared.schemas.pipeline_state import (
            ServiceInfo, ServiceEdge, ExternalService, ExternalServiceType,
        )

        # ── 1. Fill missing services from tool-sourced service_names only ───────
        # NOTE: report.frameworks is keyed by *language* (e.g. "TypeScript": "Express"),
        # NOT by service name — so we must NOT generate services from framework keys.
        # Only service_names from extract_service_definitions are reliable service identifiers.
        existing_lower = {s.name.lower() for s in report.services}

        # service_paths / dockerfile_map from extract_service_definitions
        svc_paths: dict[str, str] = tool_artifacts.get("service_paths") or {}

        # Sanitize existing services: replace LLM "Unknown" sentinels with empty strings
        # and fill empty path from the skeleton's service_paths map.
        def _clean_svc(svc: "ServiceInfo") -> "ServiceInfo":
            updates = {}
            if svc.language in ("Unknown", "unknown"):
                updates["language"] = ""
            if svc.framework in ("Unknown", "unknown"):
                updates["framework"] = ""
            if not svc.path:
                updates["path"] = svc_paths.get(svc.name, svc.name)
            return svc.model_copy(update=updates) if updates else svc

        new_services: list[ServiceInfo] = [_clean_svc(s) for s in report.services]
        for n in tool_artifacts.get("service_names") or []:
            svc_name = str(n)
            if svc_name.lower() in existing_lower:
                continue
            path_hint = svc_paths.get(svc_name, svc_name)
            new_services.append(ServiceInfo(
                name=svc_name,
                path=path_hint,
                language="",
                framework="",
                entry_point="",
                start_command="",
                build_command="",
                build_output_dir="",
                exposed_ports=[],
                dependencies={},
            ))
            existing_lower.add(svc_name.lower())

        logger.info(
            "[code_intelligence] augment: %d services from LLM + %d added from service_names = %d total",
            len(report.services),
            len(new_services) - len(report.services),
            len(new_services),
        )

        # ── 1b. Backfill empty service fields from deterministic parse ─────────
        # _parse_service_files extracts language/framework/ports/entry_point from
        # Dockerfiles/manifests — treat as ground truth over LLM guesses.
        if parsed_service_data:
            _updated: list[ServiceInfo] = []
            for svc in new_services:
                det = parsed_service_data.get(svc.name, {})
                if not det:
                    _updated.append(svc)
                    continue
                patch: dict = {}
                # Deterministic Dockerfile/manifest parsing is more reliable than
                # the model for per-service facts, so it may correct non-empty
                # hallucinated fields as well as filling blanks.
                if det.get("language") and svc.language != det["language"]:
                    patch["language"] = det["language"]
                if det.get("framework") and svc.framework != det["framework"]:
                    patch["framework"] = det["framework"]
                if det.get("path") and (not svc.path or svc.path == svc.name):
                    patch["path"] = det["path"]
                if det.get("entry_point") and svc.entry_point != det["entry_point"]:
                    patch["entry_point"] = det["entry_point"]
                if det.get("start_command") and svc.start_command != det["start_command"]:
                    patch["start_command"] = det["start_command"]
                if det.get("build_command") and svc.build_command != det["build_command"]:
                    patch["build_command"] = det["build_command"]
                if det.get("build_output_dir") and svc.build_output_dir != det["build_output_dir"]:
                    patch["build_output_dir"] = det["build_output_dir"]
                if det.get("exposed_ports") and svc.exposed_ports != det["exposed_ports"]:
                    patch["exposed_ports"] = det["exposed_ports"]
                # Manifest parse is the service-level dependency source of truth.
                if det.get("dependencies") and svc.dependencies != det["dependencies"]:
                    patch["dependencies"] = det["dependencies"]
                _updated.append(svc.model_copy(update=patch) if patch else svc)
            new_services = _updated

        # ── 2. Fix architecture_type ──────────────────────────────────────────
        arch_type = report.architecture_type
        if arch_type == ArchitectureType.UNKNOWN and len(new_services) >= 2:
            arch_type = ArchitectureType.MICROSERVICES

        # ── 3. has_compose / has_dockerfile ───────────────────────────────────
        has_compose = report.has_compose or len(new_services) >= 2
        has_dockerfile = report.has_dockerfile or has_compose or report.build_tool == "docker"
        compose_path = report.compose_path or ("docker-compose.yml" if has_compose else "")
        build_tool = report.build_tool or ("docker" if has_dockerfile else "")

        # ── 4 & 5. services_edges — prefer structural edges, merge metrics ───────
        # Build a lookup from the richer structural edges produced by
        # analyze_inter_service_communication (has protocol, pattern, latency, criticality).
        # depends_on_edges (from extract_service_definitions) only has service names.
        structural_edge_map: dict[tuple[str, str], dict] = {}
        for e in (tool_artifacts.get("services_edges") or []):
            if isinstance(e, dict):
                key = (e.get("service_from", ""), e.get("service_to", ""))
                structural_edge_map[key] = e

        edges: list[ServiceEdge] = list(report.services_edges)

        if edges:
            # LLM produced edges — fill any zero-valued metrics from structural data
            merged: list[ServiceEdge] = []
            for edge in edges:
                key = (edge.service_from, edge.service_to)
                s = structural_edge_map.get(key, {})
                update: dict = {}
                if not edge.protocol and s.get("protocol"):
                    update["protocol"] = s["protocol"]
                if edge.communication_pattern in ("sync_http", "") and s.get("communication_pattern"):
                    update["communication_pattern"] = s["communication_pattern"]
                if edge.avg_latency_ms == 0.0 and s.get("avg_latency_ms"):
                    update["avg_latency_ms"] = float(s["avg_latency_ms"])
                if edge.p99_latency_ms == 0.0 and s.get("p99_latency_ms"):
                    update["p99_latency_ms"] = float(s["p99_latency_ms"])
                if edge.frequency_per_sec == 0.0 and s.get("frequency_per_sec"):
                    update["frequency_per_sec"] = float(s["frequency_per_sec"])
                if edge.data_size_kb == 0.0 and s.get("data_size_kb"):
                    update["data_size_kb"] = float(s["data_size_kb"])
                if not edge.is_critical and s.get("is_critical"):
                    update["is_critical"] = bool(s["is_critical"])
                if edge.request_size_kb == 0.0 and s.get("request_size_kb"):
                    update["request_size_kb"] = float(s["request_size_kb"])
                if edge.response_size_kb == 0.0 and s.get("response_size_kb"):
                    update["response_size_kb"] = float(s["response_size_kb"])
                merged.append(edge.model_copy(update=update) if update else edge)
            edges = merged
        else:
            # No LLM edges — use structural edges directly (best available data)
            for e in (structural_edge_map.values() or tool_artifacts.get("depends_on_edges") or []):
                if not isinstance(e, dict):
                    continue
                try:
                    proto = e.get("protocol", "http")
                    proto_lc = proto.lower()
                    avg_ms = float(e.get("avg_latency_ms") or (
                        5.0 if ("grpc" in proto_lc or "rpc" in proto_lc) else
                        2.0 if ("redis" in proto_lc or "cache" in proto_lc) else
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

        # Fill any remaining zero latencies with protocol-appropriate defaults
        fixed_edges: list[ServiceEdge] = []
        for edge in edges:
            if edge.avg_latency_ms == 0.0 and edge.p99_latency_ms == 0.0:
                proto_lc = (edge.protocol or "").lower()
                avg = (
                    5.0 if ("grpc" in proto_lc or "rpc" in proto_lc) else
                    2.0 if ("redis" in proto_lc or "cache" in proto_lc) else
                    100.0 if ("kafka" in proto_lc or "queue" in proto_lc) else
                    50.0
                )
                edge = edge.model_copy(update={"avg_latency_ms": avg, "p99_latency_ms": avg * 4})
            fixed_edges.append(edge)

        # ── 4b. Filter garbage edges ──────────────────────────────────────────
        # analyze_inter_service_communication sometimes emits env-var names, file
        # paths, or shell assignments as service_to values.  Only keep edges where
        # both endpoints are known service names.
        _known_names = {s.name.lower() for s in new_services}
        fixed_edges = [
            e for e in fixed_edges
            if e.service_from.lower() in _known_names
            and e.service_to.lower() in _known_names
            and e.service_from.lower() != e.service_to.lower()
        ]

        # ── 6. external_services — merge from tool artifacts ──────────────────
        ext_svcs: list[ExternalService] = list(report.external_services)
        existing_ext = {s.name.lower() for s in ext_svcs}
        _EXT_TYPE_MAP: dict[str, ExternalServiceType] = {
            "queue": ExternalServiceType.QUEUE,
            "cache": ExternalServiceType.CACHE,
            "database": ExternalServiceType.DATABASE,
            "monitoring": ExternalServiceType.MONITORING,
            "tracing": ExternalServiceType.TRACING,
            "storage": ExternalServiceType.STORAGE,
            "search": ExternalServiceType.SEARCH,
        }
        for item in tool_artifacts.get("external_services") or []:
            if not isinstance(item, dict):
                continue
            name = item.get("name", "")
            if not name or name.lower() in existing_ext:
                continue
            svc_type = _EXT_TYPE_MAP.get(
                (item.get("type") or "").lower(), ExternalServiceType.MONITORING
            )
            ext_svcs.append(ExternalService(
                type=svc_type, name=name, version=item.get("version", "")
            ))
            existing_ext.add(name.lower())

        # Also infer common external service roles from finalized service names.
        # This catches names like "astronomy-db" that may not contain a concrete
        # engine token such as postgres/mysql but are still clearly backing stores.
        _NAME_EXT_RULES: list[tuple[ExternalServiceType, tuple[str, ...]]] = [
            (ExternalServiceType.DATABASE, ("-db", "_db", "database", "postgres", "mysql", "mongo")),
            (ExternalServiceType.CACHE, ("redis", "valkey", "memcache", "cache")),
            (ExternalServiceType.QUEUE, ("kafka", "rabbit", "queue", "broker")),
            (ExternalServiceType.SEARCH, ("opensearch", "elasticsearch", "search")),
            (ExternalServiceType.TRACING, ("jaeger", "zipkin", "tempo", "tracing")),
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

        # ── 7. Strip non-programming languages ────────────────────────────────
        # GitHub reports file formats and build tools as "languages" (Makefile,
        # Jinja, CMake, etc.).  Only keep actual programming languages.
        _NON_LANGUAGES = {
            "dockerfile", "makefile", "jinja", "cmake", "shell", "batchfile",
            "css", "scss", "less", "html", "svg", "yaml", "json", "toml",
            "markdown", "text", "nix", "hcl", "terraform",
        }
        languages = [l for l in report.languages if l.lower() not in _NON_LANGUAGES]

        # Rebuild frameworks/package managers from finalized services below.
        # The LLM tends to fill language defaults (Gin/FastAPI/Spring Boot) even
        # when manifests do not support them, so do not preserve those guesses.
        frameworks: dict[str, str] = {}
        package_managers: dict[str, str] = {}
        # runtime_versions: only keep keys that are actual programming language names.
        # The LLM sometimes puts package names (e.g. "python-package") or ecosystem
        # names as keys when it can't find a clean version tag.
        _VALID_LANG_RV = {
            "python", "typescript", "javascript", "go", "java", "kotlin",
            "c#", "ruby", "php", "rust", "elixir", "erlang", "swift",
            "c++", "scala", "haskell", "perl", "r", "dart", "lua",
        }
        # Languages whose versions must contain a '.' (e.g. Kotlin 2.1, not JVM target '8' or '11').
        # Node-style single-number versions (22, 24) are valid for JS/TS, so those are exempted.
        _DOTTED_VERSION_LANGS = {"kotlin", "elixir", "erlang", "rust", "php", "ruby", "swift",
                                 "haskell", "scala", "perl", "dart", "lua", "c++", "c#"}
        runtime_versions = {
            k: v for k, v in report.runtime_versions.items()
            if k.lower() in _VALID_LANG_RV
            and v and str(v).lower() not in ("none", "unknown", "")
            and str(v)[0].isdigit()  # version tags always start with a digit
            and (k.lower() not in _DOTTED_VERSION_LANGS or "." in str(v))
        }
        # TypeScript is transpiled and Kotlin uses the JVM; single-number values
        # here are almost always Node/JDK/Gradle targets, not language versions.
        for _tool_runtime_lang in ("TypeScript", "Kotlin", "C++"):
            runtime_versions.pop(_tool_runtime_lang, None)

        # ── 7b. Deduplicate languages (preserve order, case-insensitive) ───────
        _seen_langs: set[str] = set()
        _deduped: list[str] = []
        for _lang in languages:
            if _lang.lower() not in _seen_langs:
                _seen_langs.add(_lang.lower())
                _deduped.append(_lang)
        languages = _deduped

        # ── 7c. Override runtime_versions with deterministic Dockerfile FROM tags ─
        # Dockerfile-derived versions are ground truth; always prefer them over
        # LLM guesses (which tend to be hallucinated future versions).
        if parsed_service_data:
            _merged_rv = dict(runtime_versions)
            for _det in parsed_service_data.values():
                _lang = _det.get("language", "")
                _ver  = _det.get("runtime_version", "")
                if _lang in {"TypeScript", "Kotlin", "C++"}:
                    continue
                if _lang and _ver:
                    _merged_rv[_lang] = _ver  # override LLM version
            runtime_versions = _merged_rv

        # ── 7d. Rebuild frameworks/package_managers from deterministic service data ─
        # new_services now has language+framework set from Dockerfiles (step 1b).
        # Overwrite LLM-hallucinated entries with ground-truth values; fill gaps.
        _default_pm_map: dict[str, str] = {
            "Go": "go mod", "Python": "pip", "JavaScript": "npm",
            "TypeScript": "npm", "Java": "maven", "Kotlin": "gradle",
            "C#": "nuget", "PHP": "composer", "Ruby": "bundler",
            "Rust": "cargo", "Elixir": "mix", "C++": "cmake",
        }
        _framework_sets: dict[str, set[str]] = {}
        for svc in new_services:
            _l = svc.language
            if not _l or _l.lower() in _NON_LANGUAGES:
                continue
            _f = svc.framework
            if _f and _f.lower() not in ("none", "unknown"):
                _framework_sets.setdefault(_l, set()).add(_f)
            if _l not in package_managers and _l in _default_pm_map:
                package_managers[_l] = _default_pm_map[_l]
        frameworks = {
            _lang: ", ".join(sorted(_values))
            for _lang, _values in _framework_sets.items()
            if _values
        }

        # ── 8. Detect ci_cd_platform ──────────────────────────────────────────
        ci_cd = report.ci_cd_platform
        ci_cd_config_path = report.ci_cd_config_path
        deployment_target = report.deployment_target

        # Apply deterministic CI/CD data — always prefer parsed workflow content
        # over LLM guesses, which are frequently wrong or blank.
        if cicd_data:
            _det_plat   = cicd_data.get("platform", "")
            _det_path   = cicd_data.get("config_path", "")
            _det_target = cicd_data.get("deployment_target", "")
            if _det_plat:
                ci_cd = _det_plat
                logger.info("[code_intelligence] ci_cd_platform overridden by cicd_data: %r", ci_cd)
            if _det_path:
                ci_cd_config_path = _det_path
            if _det_target:
                deployment_target = _det_target
                logger.info("[code_intelligence] deployment_target from cicd_data: %r", deployment_target)

        if not ci_cd:
            # Infer from repo structure hints in tool_artifacts or service_names
            if any("github" in str(v).lower() for v in tool_artifacts.values()):
                ci_cd = "github_actions"

        # ── 8a. Build dependencies dict from syft SBOM packages ──────────────────
        # Syft is the authoritative source — always prefer it when available.
        # The LLM's dependencies field is unreliable: it may contain shell error
        # messages from the fallback manifest parser or hallucinated package names.
        _SBOM_TYPE_TO_ECOSYSTEM: dict[str, str] = {
            "python":        "python",
            "pip":           "python",
            "wheel":         "python",
            "egg":           "python",
            "npm":           "node",
            "yarn":          "node",
            "go-module":     "go",
            "gem":           "ruby",
            "cargo":         "rust",
            "rust-crate":    "rust",
            "java-archive":  "java",
            "maven-jar":     "java",
            "jar":           "java",
            "php-composer":  "php",
            "dotnet":        "dotnet",
        }
        sbom_packages = tool_artifacts.get("sbom_packages") or []
        if sbom_packages:
            # Always prefer syft SBOM over LLM output
            _deps_by_ecosystem: dict[str, dict[str, str]] = {}
            for _pkg in sbom_packages:
                _pname = _pkg.get("name", "")
                _pver  = _pkg.get("version", "")
                _ptype = (_pkg.get("type", "") or "").lower()
                if not _pname:
                    continue
                _eco = _SBOM_TYPE_TO_ECOSYSTEM.get(_ptype, _ptype) or "other"
                _deps_by_ecosystem.setdefault(_eco, {})[_pname] = _pver
            if _deps_by_ecosystem:
                logger.info(
                    "[code_intelligence] dependencies: using syft SBOM (%d packages, %d ecosystems)",
                    len(sbom_packages), len(_deps_by_ecosystem),
                )
                dependencies = dict(_deps_by_ecosystem)
            else:
                dependencies = {}
        else:
            # No syft data — keep LLM output only if it looks valid (no shell errors)
            _raw_llm_deps = dict(report.dependencies)
            _ERROR_TOKENS = ("cat:", "command terminated", "no such file", "permission denied")
            _has_garbage = any(
                any(t in str(k).lower() or t in str(v).lower() for t in _ERROR_TOKENS)
                for k, v in _raw_llm_deps.items()
            )
            dependencies = {} if _has_garbage else _raw_llm_deps
            if _has_garbage:
                logger.warning(
                    "[code_intelligence] dependencies: LLM output contained shell errors — cleared"
                )

        # ── 8b. Aggregate exposed_ports across all services ────────────────────
        # Top-level exposed_ports is the union of per-service EXPOSE directives.
        # Use LLM's list only when no service-level data is available.
        _seen_ports: set[int] = set()
        _all_ports: list[int] = []
        for _svc in new_services:
            for _p in (_svc.exposed_ports or []):
                if _p not in _seen_ports:
                    _seen_ports.add(_p)
                    _all_ports.append(_p)
        exposed_ports = sorted(_all_ports) if _all_ports else list(report.exposed_ports)

        # ── 9. Compute workload profiles from finalized topology ───────────────
        # Always run here (after edges are fixed) so we get consistent profiles
        # regardless of which parse path was taken (structured_response vs data dict).
        from backend.shared.schemas.pipeline_state import ServiceWorkloadProfile, WorkloadType

        _in_deg:   dict[str, int]   = {s.name: 0   for s in new_services}
        _out_deg:  dict[str, int]   = {s.name: 0   for s in new_services}
        _crit_in:  dict[str, int]   = {s.name: 0   for s in new_services}
        _qps_in:   dict[str, float] = {s.name: 0.0 for s in new_services}
        for _e in fixed_edges:
            if _e.service_to in _in_deg:
                _in_deg[_e.service_to]  += 1
                _qps_in[_e.service_to]  += _e.frequency_per_sec
                if _e.is_critical:
                    _crit_in[_e.service_to] += 1
            if _e.service_from in _out_deg:
                _out_deg[_e.service_from] += 1

        _MEM_KW  = {"redis", "valkey", "memcach", "cache", "session", "store", "-db",
                    "database", "postgres", "mysql", "mongo", "sqlite"}
        _IO_KW   = {"kafka", "queue", "broker", "stream", "collect", "export",
                    "monitor", "trace", "search", "elastic", "metric", "log",
                    "sink", "forwarder", "relay", "proxy", "gateway"}
        # Generic compute-heavy patterns — avoids repo-specific names like "locust","fraud"
        _CPU_KW  = {"worker", "processor", "compute", "inference", "llm", "ml",
                    "ai", "crunch", "compress", "encrypt", "render", "transform",
                    "batch", "job", "task", "pipeline"}
        _LANG_IO = {"Python", "JavaScript", "TypeScript", "Ruby", "PHP", "Elixir"}
        _LANG_CPU = {"Go", "Rust", "C++", "Java", "Kotlin", "C#"}

        workload_profiles: list[ServiceWorkloadProfile] = []
        for _svc in new_services:
            _n  = _svc.name
            _nl = _n.lower()
            _lang = _svc.language or ""

            if any(_w in _nl for _w in _MEM_KW):
                _wtype = WorkloadType.MEMORY_BOUND
            elif any(_w in _nl for _w in _IO_KW):
                _wtype = WorkloadType.IO_BOUND
            elif any(_w in _nl for _w in _CPU_KW):
                _wtype = WorkloadType.CPU_BOUND
            elif _lang in _LANG_CPU:
                _wtype = WorkloadType.CPU_BOUND
            elif _lang in _LANG_IO:
                _wtype = WorkloadType.IO_BOUND
            else:
                _wtype = WorkloadType.BALANCED

            _ind  = _in_deg.get(_n, 0)
            _outd = _out_deg.get(_n, 0)
            _crit = _crit_in.get(_n, 0)
            _qps  = _qps_in.get(_n, 0.0)
            _crit_score = round(_crit / max(_ind, 1), 2)
            _is_bn      = _ind >= 5
            _is_hp      = _crit_score >= 0.5

            # Scale replicas with incoming QPS
            _replicas = 3 if _qps >= 50 else 2 if _qps >= 15 else 1

            # CPU / memory by workload and language
            if _wtype == WorkloadType.MEMORY_BOUND:
                _cpu, _mem = "0.25", "512Mi"
            elif _wtype == WorkloadType.CPU_BOUND or _lang in ("Java", "Kotlin", "C#"):
                _cpu, _mem = "0.5", "512Mi"
            else:
                _cpu, _mem = "0.25", "256Mi"

            # Bump resources for high-traffic services
            if _replicas >= 3:
                _cpu = "0.5"
                _mem = "512Mi"

            workload_profiles.append(ServiceWorkloadProfile(
                service_name      = _n,
                workload_type     = _wtype,
                estimated_qps     = max(_qps, 5.0),
                in_degree         = _ind,
                out_degree        = _outd,
                criticality_score = _crit_score,
                is_bottleneck     = _is_bn,
                is_hot_path       = _is_hp,
                recommended_replicas = _replicas,
                recommended_cpu      = _cpu,
                recommended_memory   = _mem,
                notes = "",
            ))

        # ── 10. Backfill exposed_ports with language defaults ────────────────────
        # When the grep batch found no EXPOSE and Dockerfile parse missed it,
        # fall back to canonical port conventions so K8s Services have valid ports.
        _DEFAULT_PORT: dict[str, int] = {
            "Go": 8080, "Python": 8080, "TypeScript": 3000, "JavaScript": 3000,
            "Java": 8080, "Kotlin": 8080, "C#": 8080, "Rust": 8080,
            "PHP": 80, "Ruby": 3000, "Elixir": 4000,
        }
        _backfilled_svcs: list[ServiceInfo] = []
        for _svc in new_services:
            if not _svc.exposed_ports and _svc.language in _DEFAULT_PORT:
                _svc = _svc.model_copy(
                    update={"exposed_ports": [_DEFAULT_PORT[_svc.language]]}
                )
            _backfilled_svcs.append(_svc)
        new_services = _backfilled_svcs

        # Re-aggregate top-level exposed_ports after port backfill
        _seen_p2: set[int] = set()
        _all_p2: list[int] = []
        for _svc in new_services:
            for _p in (_svc.exposed_ports or []):
                if _p not in _seen_p2:
                    _seen_p2.add(_p)
                    _all_p2.append(_p)
        if _all_p2:
            exposed_ports = sorted(_all_p2)

        # ── 11. Generate storage_specs from external services ─────────────────────
        # Stateful services (DB, cache, queue, search) need PVCs.  Derive specs
        # from the external_services list rather than relying on LLM output.
        from backend.shared.schemas.pipeline_state import StorageSpec, ConfigSpec, IngressRoute, NodeAffinitySpec

        # ── 10b. Generate config_specs / env vars from compose skeleton ─────────
        config_specs: list[ConfigSpec] = list(report.config_specs)
        existing_config_names = {c.name for c in config_specs}
        required_env_vars: set[str] = set(report.required_env_vars or [])
        optional_env_vars: set[str] = set(report.Optional_env_vars or [])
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
                if isinstance(_env_entries, dict):
                    _iter_env = [f"{k}={v}" for k, v in _env_entries.items()]
                else:
                    _iter_env = [str(e) for e in _env_entries]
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
                for _vol in _vol_entries if isinstance(_vol_entries, list) else []:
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
                        name=str(_svc_name),
                        type="configmap",
                        keys=_mounted_files,
                        env_vars=_env_map,
                    ))
                    existing_config_names.add(str(_svc_name))

        # Regenerate storage specs from detected external services.  LLM-provided
        # specs often use generic/wrong paths (e.g. Grafana mounted at /prometheus).
        existing_storage_names: set[str] = set()
        storage_specs: list[StorageSpec] = []

        _EXT_STORAGE: dict = {
            # type → (mount_path, size, storage_class, access_mode)
            "database":  ("/var/lib/postgresql/data",       "20Gi", "premium",  "ReadWriteOnce"),
            "cache":     ("/data",                           "5Gi",  "standard", "ReadWriteOnce"),
            "queue":     ("/var/lib/data",                   "20Gi", "standard", "ReadWriteOnce"),
            "search":    ("/usr/share/opensearch/data",      "30Gi", "standard", "ReadWriteOnce"),
            "monitoring":("/prometheus",                     "10Gi", "standard", "ReadWriteOnce"),
            "tracing":   ("/badger",                         "10Gi", "standard", "ReadWriteOnce"),
            "storage":   ("/data",                           "50Gi", "standard", "ReadWriteMany"),
        }
        _SERVICE_STORAGE_PATHS = {
            "grafana": "/var/lib/grafana",
            "prometheus": "/prometheus",
            "opensearch": "/usr/share/opensearch/data",
            "jaeger": "/badger",
            "astronomy-db": "/var/lib/postgresql/data",
        }
        for _ext in ext_svcs:
            if _ext.name in existing_storage_names:
                continue
            _stype = str(_ext.type.value if hasattr(_ext.type, "value") else _ext.type).lower()
            if _stype in _EXT_STORAGE:
                _mp, _sz, _sc, _am = _EXT_STORAGE[_stype]
                _mp = _SERVICE_STORAGE_PATHS.get(_ext.name.lower(), _mp)
                storage_specs.append(StorageSpec(
                    service_name=_ext.name,
                    mount_path=_mp,
                    size=_sz,
                    storage_class=_sc,
                    access_mode=_am,
                    retention_on_delete=(_stype == "database"),
                ))
                existing_storage_names.add(_ext.name)

        logger.info(
            "[code_intelligence] storage_specs: %d entries (%d from external services)",
            len(storage_specs),
            len(storage_specs) - len(report.storage_specs),
        )

        # ── 12. Generate ingress_routes from gateway edges ────────────────────────
        # Any service directly reachable from the proxy/gateway becomes a route.
        # Regenerate routes instead of preserving LLM routes; the model often
        # points "/" at the backend frontend instead of the gateway/proxy.
        ingress_routes: list[IngressRoute] = []
        existing_route_svcs: set[str] = set()

        _proxy_names = {
            _s.name for _s in new_services
            if any(_h in _s.name.lower() for _h in {"proxy", "gateway", "router", "ingress", "lb", "edge"})
        }

        # Build a port lookup from finalized services
        _svc_port_map: dict[str, int] = {
            _s.name: (_s.exposed_ports[0] if _s.exposed_ports else 8080)
            for _s in new_services
        }

        _primary_proxy = next(iter(sorted(_proxy_names)), "")
        if _primary_proxy:
            ingress_routes.append(IngressRoute(
                path="/",
                service_name=_primary_proxy,
                service_port=_svc_port_map.get(_primary_proxy, 8080),
                protocols=["http", "https"],
                tls_enabled=False,
                auth_required=False,
            ))
            existing_route_svcs.add(_primary_proxy)

        # Identify the primary frontend: the web-language service that receives
        # the most traffic from the proxy.  It gets path "/"; all others get "/{name}".
        # This generalizes across repos regardless of what the service is named.
        _web_langs = {"TypeScript", "JavaScript", "PHP", "Ruby", "Python", "Elixir"}
        _proxy_targets_from_edges = [
            e.service_to for e in fixed_edges if e.service_from in _proxy_names
        ]
        _web_targets = [
            t for t in _proxy_targets_from_edges
            if any(s.name == t and s.language in _web_langs for s in new_services)
        ]
        # The web-language service with the most outbound edges is the main frontend
        _main_frontend: str | None = None
        if _web_targets:
            _out_counts = {n: _out_deg.get(n, 0) for n in set(_web_targets)}
            _main_frontend = max(_out_counts, key=lambda k: _out_counts[k])

        for _edge in fixed_edges:
            if _edge.service_from not in _proxy_names:
                continue
            _target = _edge.service_to
            if _target in existing_route_svcs:
                continue
            _port = _svc_port_map.get(_target, 8080)
            _target_lc = _target.lower()
            _ui_route = any(_tok in _target_lc for _tok in ("jaeger", "grafana", "prometheus", "flagd-ui", "docs"))
            _proto = ["http", "https"] if _ui_route else (
                ["grpc"] if _edge.protocol in ("grpc", "rpc") else ["http", "https"]
            )
            _path = "/" if _target == _main_frontend else f"/{_target}"
            if _path == "/" and _primary_proxy:
                _path = f"/{_target}"
            ingress_routes.append(IngressRoute(
                path=_path,
                service_name=_target,
                service_port=_port,
                protocols=_proto,
                tls_enabled=False,
                auth_required=False,
            ))
            existing_route_svcs.add(_target)

        logger.info("[code_intelligence] ingress_routes: %d routes", len(ingress_routes))

        # ── 13. Generate node_affinity_specs from workload profiles ───────────────
        node_affinity_specs: list[NodeAffinitySpec] = list(report.node_affinity_specs)
        existing_affinity_svcs = {n.service_name for n in node_affinity_specs}

        _POOL_BY_WORKLOAD: dict[str, str] = {
            "cpu_bound":    "compute-optimized",
            "memory_bound": "memory-optimized",
            "io_bound":     "general",
            "balanced":     "general",
        }
        for _prof in workload_profiles:
            if _prof.service_name in existing_affinity_svcs:
                continue
            _wtype_str = str(
                _prof.workload_type.value if hasattr(_prof.workload_type, "value")
                else _prof.workload_type
            ).lower()
            node_affinity_specs.append(NodeAffinitySpec(
                service_name=_prof.service_name,
                node_pool=_POOL_BY_WORKLOAD.get(_wtype_str, "general"),
                zone_spread=_prof.recommended_replicas >= 2,
                data_locality=_wtype_str == "memory_bound",
                gpu_required="llm" in _prof.service_name.lower(),
            ))
            existing_affinity_svcs.add(_prof.service_name)

        # ── 14. Set report-level health_endpoint ─────────────────────────────────
        # Use HEALTHCHECK CMD from Dockerfile when available; otherwise default
        # to the most common health path observed across all services.
        health_endpoint = report.health_endpoint
        if not health_endpoint and parsed_service_data:
            _hc_paths: list[str] = []
            for _det in parsed_service_data.values():
                _hc_line = _det.get("healthcheck_line", "")
                if not _hc_line:
                    continue
                # Extract URL path from: HEALTHCHECK --interval=5s CMD curl http://localhost:8080/health
                _hc_m = re.search(r'https?://[^/\s]+(/[^\s"\']*)', _hc_line)
                if _hc_m:
                    _hc_paths.append(_hc_m.group(1))
            if _hc_paths:
                # Use the most common path
                health_endpoint = max(set(_hc_paths), key=_hc_paths.count)

        if not health_endpoint:
            # Universal default — works for Go, Python, Java, Node, .NET
            health_endpoint = "/health"

        # ── 15. Detect API gateway type and enable HPA deterministically ─────────
        # Always scan services — never use the LLM's value directly, since the LLM
        # alternates between 'nginx'/'Envoy'/'kong'/'' across runs.
        # Match proxy/gateway services by name first (high confidence), then
        # fall back to entry_point scanning only for services whose name already
        # suggests a routing role — avoids false positives from static-file nginx
        # servers (e.g. image-provider) being labelled as the API gateway.
        _PROXY_NAME_HINTS = {"proxy", "gateway", "router", "ingress", "edge", "lb"}
        _GW_KEYWORDS: list[tuple[str, str]] = [
            ("envoy",   "envoy"),
            ("traefik", "traefik"),
            ("kong",    "kong"),
            ("istio",   "istio"),
            ("nginx",   "nginx"),
        ]
        api_gateway_enabled = False
        api_gateway_type    = ""
        for _svc in new_services:
            _name_lc = _svc.name.lower()
            _is_proxy_name = any(_h in _name_lc for _h in _PROXY_NAME_HINTS)
            _haystack = f"{_name_lc} {_svc.entry_point} {_svc.start_command}".lower()
            # Also include raw Dockerfile content for proxy-named services
            if _is_proxy_name and parsed_service_data and _svc.name in parsed_service_data:
                _haystack += " " + parsed_service_data[_svc.name].get("dockerfile", "").lower()
            for _kw, _gw in _GW_KEYWORDS:
                # For non-proxy-named services only match on the service name itself
                if _kw in _name_lc or (_is_proxy_name and _kw in _haystack):
                    api_gateway_enabled = True
                    api_gateway_type    = _gw
                    logger.info(
                        "[code_intelligence] api_gateway: matched %r via service %r (name_match=%s, proxy_haystack_match=%s)",
                        _gw, _svc.name, _kw in _name_lc, _is_proxy_name and _kw in _haystack,
                    )
                    break
            if api_gateway_enabled:
                break
        # Fall back to LLM assessment only if deterministic scan found nothing
        if not api_gateway_enabled:
            logger.info(
                "[code_intelligence] api_gateway: deterministic scan found nothing; "
                "falling back to LLM (enabled=%s type=%r)",
                report.api_gateway_enabled, report.api_gateway_type,
            )
            api_gateway_enabled = report.api_gateway_enabled
            api_gateway_type    = report.api_gateway_type or ""
        logger.info(
            "[code_intelligence] api_gateway final: enabled=%s type=%r",
            api_gateway_enabled, api_gateway_type,
        )

        # HPA: enable whenever any service needs 2+ replicas based on topology.
        enable_hpa = report.enable_hpa or any(
            p.recommended_replicas >= 2 for p in workload_profiles
        )

        return report.model_copy(update={
            "services":                    new_services,
            "architecture_type":           arch_type,
            "has_compose":                 has_compose,
            "has_dockerfile":              has_dockerfile,
            "compose_path":               compose_path,
            "build_tool":                  build_tool,
            "services_edges":              fixed_edges,
            "services_workload_profiles":  workload_profiles,
            "external_services":           ext_svcs,
            "languages":                   languages,
            "frameworks":                  frameworks,
            "package_managers":            package_managers,
            "runtime_versions":            runtime_versions,
            "dependencies":                dependencies,
            "exposed_ports":               exposed_ports,
            "ci_cd_platform":              ci_cd,
            "ci_cd_config_path":           ci_cd_config_path,
            "deployment_target":           deployment_target,
            "api_gateway_enabled":         api_gateway_enabled,
            "api_gateway_type":            api_gateway_type,
            "enable_hpa":                  enable_hpa,
            "container_registry":          "nephelixacr.azurecr.io",
            "storage_specs":               storage_specs,
            "config_specs":                config_specs,
            "required_env_vars":           sorted(required_env_vars),
            "Optional_env_vars":           sorted(optional_env_vars),
            "ingress_routes":              ingress_routes,
            "node_affinity_specs":         node_affinity_specs,
            "health_endpoint":             health_endpoint,
        })
    
if __name__ == "__main__":
    async def main():
        agent = CodeIntelligenceAgent()

        state = PipelineState(
            repo_url="https://github.com/open-telemetry/opentelemetry-demo",
            run_id=str(uuid4()),
            user_id="test_user"
        )

        result = await agent._execute(state)
        print(result)

    asyncio.run(main())
