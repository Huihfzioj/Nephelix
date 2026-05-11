import base64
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

            # --- Single in-sandbox parse pass -----------------------------------
            # Reads Dockerfiles + manifests IN the sandbox, parses language /
            # framework / ports / commands there, and outputs only the compact
            # metadata dict (~15 KB base64 for 30 services vs ~150 KB for raw
            # file content).  Small output means far fewer PTY rows, which
            # eliminates the ACI WebSocket PTY injection errors seen when large
            # base64 payloads traversed hundreds of 256-column PTY rows.
            _svc_for_parse = {n: service_paths.get(n, n) for n in all_services}

            _ansi_re = re.compile(
                r'\x1b(?:'
                r'\[[\x20-\x3f]*[\x40-\x7e]'          # CSI
                r'|[\x20-\x2f]+[\x40-\x7e]'            # nF (ESC(B etc.)
                r'|\][^\x07\x1b]*(?:\x07|\x1b\\)'      # OSC
                r'|[P\^_X][^\x1b]*\x1b\\'              # DCS/PM/APC/SOS
                r'|[@-~]'                                # Fe/Fp
                r')'
            )
            def _clean_pty(raw: str) -> str:
                cleaned = _ansi_re.sub("", raw)
                return re.sub(r'[\x00-\x1f\x7f�]', '', cleaned).strip()

            def _extract_b64(raw: str) -> str:
                m = re.search(r'\|\|(.*?)\|\|', raw, re.DOTALL)
                if not m:
                    return ""
                # Strip = signs first (PTY may inject spurious = in output),
                # then add correct padding so b64decode never sees len%4==1.
                data = re.sub(r'[^A-Za-z0-9+/]', '', m.group(1))
                return data + '=' * ((4 - len(data) % 4) % 4)

            _parse_lines = [
                "import json,glob as _g,base64 as _b",
                "_FL={'golang':'Go','python':'Python','node':'JavaScript',"
                    "'oven/bun':'JavaScript','denoland/deno':'TypeScript',"
                    "'eclipse-temurin':'Java','openjdk':'Java','amazoncorretto':'Java',"
                    "'gcr.io/distroless/java':'Java','bellsoft/liberica':'Java',"
                    "'azul/zulu':'Java','gradle':'Java','maven':'Java',"
                    "'mcr.microsoft.com/dotnet':'C#','dotnet/aspnet':'C#',"
                    "'dotnet/runtime':'C#','dotnet/sdk':'C#',"
                    "'rust':'Rust','php':'PHP','ruby':'Ruby',"
                    "'elixir':'Elixir','hexpm/elixir':'Elixir','erlang':'Erlang',"
                    "'kotlin':'Kotlin','swift':'Swift','gcc':'C++','clang':'C++',"
                    "'scala':'Scala','pytorch/pytorch':'Python','tensorflow/tensorflow':'Python'}",
                "_IP=('nginx:','nginx@','envoyproxy/','traefik:','traefik@','haproxy:',"
                    "'jaegertracing/','prom/','grafana/','otel/','ghcr.io/open-telemetry/',"
                    "'ghcr.io/open-feature/','postgres:','postgres@','mysql:','mysql@',"
                    "'mariadb:','mongo:','cassandra:','couchdb:','neo4j:',"
                    "'redis:','redis@','memcached:','valkey/','opensearchproject/',"
                    "'elasticsearch:','bitnami/kafka','confluentinc/','apache/kafka',"
                    "'rabbitmq:','nats:','minio/','vault:','consul:',"
                    "'influxdb:','telegraf:')",
                "_MFW={'requirements.txt':{'fastapi':'FastAPI','flask':'Flask','django':'Django','grpc':'gRPC','locust':'Locust'},"
                     "'pyproject.toml':{'fastapi':'FastAPI','flask':'Flask','django':'Django'},"
                     "'package.json':{'@nestjs/core':'NestJS','express':'Express','fastify':'Fastify'},"
                     "'go.mod':{'gin-gonic/gin':'Gin','labstack/echo':'Echo','gofiber/fiber':'Fiber','google.golang.org/grpc':'gRPC'},"
                     "'Cargo.toml':{'actix-web':'Actix-Web','rocket':'Rocket','axum':'Axum','tonic':'Tonic'},"
                     "'pom.xml':{'spring-boot':'Spring Boot','quarkus':'Quarkus','micronaut':'Micronaut'},"
                     "'build.gradle':{'org.springframework.boot':'Spring Boot','quarkus':'Quarkus'},"
                     "'build.gradle.kts':{'org.springframework.boot':'Spring Boot','quarkus':'Quarkus'},"
                     "'Gemfile':{'rails':'Rails','sinatra':'Sinatra'},"
                     "'composer.json':{'laravel/framework':'Laravel','symfony/':'Symfony'},"
                     "'mix.exs':{'phoenix':'Phoenix','plug':'Plug'}}",
                "_MFL={'mix.exs':'Elixir','Gemfile':'Ruby','Cargo.toml':'Rust','go.mod':'Go',"
                     "'CMakeLists.txt':'C++','composer.json':'PHP','build.gradle':'Java','build.gradle.kts':'Kotlin'}",
                "_MN=['requirements.txt','pyproject.toml','package.json','go.mod','CMakeLists.txt',"
                    "'Cargo.toml','pom.xml','build.gradle','build.gradle.kts','Gemfile','composer.json','mix.exs']",
                "_BK=['npm run','npm ci','go build','cargo build','mvn','gradlew',"
                    "'dotnet build','mix release','pip install -r','yarn build','pnpm build']",
                f"_S={repr(_svc_for_parse)}",
                f"_D={repr(df_paths)}",
                "res={}",
                "for nm,sp in _S.items():",
                " dp=_D.get(nm,sp+'/Dockerfile')",
                " lg='';fw='';ep='';sc='';bc='';rv='';pts=[];mfn='';av={};dt=''",
                " try:",
                "  dt=open('/repo/'+dp).read()",
                "  for rl in dt.splitlines():",
                "   l=rl.strip()",
                "   if not l or l.startswith('#'):continue",
                "   u=l.upper()",
                "   if u.startswith('ARG ') and '=' in l[4:]:",
                "    k,v=l[4:].split('=',1);k=k.strip();v=v.strip().strip('\"').strip(\"'\")",
                "    if k.endswith('_VERSION') and v and v[0].isdigit():av[k]=v",
                "   elif u.startswith('FROM ') and not lg:",
                "    rest=l[5:].split();img=next((t for t in rest if not t.startswith('--')),'');il=img.lower()",
                "    for pfx in('docker.io/library/','docker.io/'):",
                "     if il.startswith(pfx):il=il[len(pfx):];break",
                "    if not any(il.startswith(p.lower()) for p in _IP):",
                "     for pfx,lng in _FL.items():",
                "      if il.startswith(pfx.lower()):",
                "       lg=lng",
                "       if ':' in il:",
                "        tag=il.split(':')[1].split('-')[0]",
                "        if tag.startswith('${') and tag.endswith('}'):rv=av.get(tag[2:-1],'')",
                "        elif tag and tag[0].isdigit():rv=tag",
                "       break",
                "   elif u.startswith('EXPOSE '):",
                "    for tok in l[7:].split():",
                "     p=tok.split('/')[0]",
                "     if p.isdigit() and int(p) not in pts:pts.append(int(p))",
                "   elif u.startswith('RUN ') and not bc:",
                "    cmd=l[4:].strip()",
                "    if not cmd.startswith(('apt-get','apt ','apk ','yum ','dnf ')) and any(kw in cmd for kw in _BK):bc=cmd[:200]",
                "   elif u.startswith('ENTRYPOINT '):",
                "    try:parts=json.loads(l[11:]);ep=' '.join(str(p) for p in parts);sc=ep",
                "    except:ep=l[11:].strip();sc=ep",
                "   elif u.startswith('CMD ') and not sc:",
                "    try:parts=json.loads(l[4:]);sc=' '.join(str(p) for p in parts);ep=ep or sc",
                "    except:sc=l[4:].strip();ep=ep or sc",
                " except:pass",
                " mt=''",
                " for mf in _MN:",
                "  try:mt=open('/repo/'+sp+'/'+mf).read(3000);mfn=mf;break",
                "  except:pass",
                " if not mt:",
                "  for _f in _g.glob('/repo/'+sp+'/*.csproj'):",
                "   try:mt=open(_f).read(3000);mfn=_f.split('/')[-1];break",
                "   except:pass",
                " if mt and mfn:",
                "  for kw,fn in _MFW.get(mfn,{}).items():",
                "   if kw.lower() in mt.lower():fw=fn;break",
                "  if mfn in _MFL:",
                "   ml=_MFL[mfn]",
                "   if not lg:lg=ml",
                "   elif mfn=='build.gradle.kts' and lg=='Java':lg='Kotlin'",
                "  if not lg and mfn.endswith('.csproj'):lg='C#'",
                " if mfn=='package.json' and lg not in('JavaScript','TypeScript'):lg='JavaScript'",
                " if lg=='JavaScript':",
                "  if 'tsconfig.json' in dt.lower() or (mt and 'typescript' in mt.lower()):lg='TypeScript'",
                " if lg and not rv:",
                "  an={'Elixir':'ELIXIR_VERSION','Python':'PYTHON_VERSION','Go':'GO_VERSION',"
                    "'Java':'JAVA_VERSION','Ruby':'RUBY_VERSION','PHP':'PHP_VERSION',"
                    "'Rust':'RUST_VERSION','C#':'DOTNET_VERSION',"
                    "'JavaScript':'NODE_VERSION','TypeScript':'NODE_VERSION'}.get(lg)",
                "  if an and av.get(an):rv=av[an]",
                " res[nm]={'language':lg,'framework':fw,'entry_point':ep,'start_command':sc,"
                         "'build_command':bc,'exposed_ports':pts,'runtime_version':rv,'manifest_file':mfn}",
                "import sys;sys.stdout.write('||'+_b.b64encode(json.dumps(res).encode()).decode()+'||\\n');sys.stdout.flush()",
            ]
            _parse_script = "\n".join(_parse_lines)
            # ACI exec splits the joined command on spaces and does NOT run a
            # shell, so `echo … | python3 -c …` doesn't actually pipe — it
            # treats `|` as a literal arg to echo.  Use the same two-step
            # write-then-execute pattern as _run_kompose: write the script to
            # /tmp via a space-free python3 -c expression (one argv token),
            # then execute it with python3 PATH.
            _parse_b64 = base64.b64encode(_parse_script.encode()).decode()
            _parse_write_expr = (
                f"open('/tmp/svc_parse.py','wb')"
                f".write(__import__('base64').b64decode(b'{_parse_b64}'))"
            )
            await loop.run_in_executor(
                None, lambda: vcs.exec(["python3", "-c", _parse_write_expr], timeout=20)
            )
            parse_result = await loop.run_in_executor(
                None, lambda: vcs.exec(["python3", "/tmp/svc_parse.py"], timeout=90)
            )
            _raw_stdout = parse_result.stdout or ""
            _raw_stderr = (parse_result.stderr or "")[:300]
            logger.info(
                "[code_intelligence] parse exec: exit=%s stdout_len=%d has_sentinel=%s stderr=%r",
                parse_result.exit_code,
                len(_raw_stdout),
                "||" in _raw_stdout,
                _raw_stderr,
            )
            try:
                raw_out = _clean_pty(_raw_stdout)
                b64_payload = _extract_b64(raw_out)
                if b64_payload:
                    out["_sandbox_parsed"] = json.loads(base64.b64decode(b64_payload).decode())
                    logger.info(
                        "[code_intelligence] sandbox parse: %d services with metadata",
                        len(out["_sandbox_parsed"]),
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

        async with vcs.sandbox(repo_url, settings.GITHUB_TOKEN) as _:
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
                    if isinstance(sk, dict):
                        svc_paths_for_parser.update(sk.get("service_paths") or {})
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

            kompose_manifests: dict[str, str] = {}
            kompose_unresolved: list[str] = []
            kubernetes_manifests: dict[str, str] = {}
            manifest_source = "synthesise"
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

        report = self._assemble_report(
            prefetched_meta, tool_artifacts, parsed_service_data, cicd_data, iac_flags
        )
        updates: dict[str, Any] = {"manifest_source": manifest_source}
        if kompose_manifests:
            updates["kompose_manifests"] = kompose_manifests
        if kompose_unresolved:
            updates["kompose_unresolved"] = kompose_unresolved
        if kubernetes_manifests:
            updates["kubernetes_manifests"] = kubernetes_manifests
        report = report.model_copy(update=updates)
        self._save_normalized_output(report, repo_url)
        return {"architecture_report": report}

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
            _script = "\n".join([
                "import json,glob,os",
                # K8s detection: check common directories first, then sample YAML files
                "def _k8s():",
                " for d in['k8s','kubernetes','manifests','kube','deploy']:",
                "  if glob.glob(f'/repo/{d}/**/*.yaml',recursive=True):return True",
                " for f in glob.glob('/repo/**/*.yaml',recursive=True)[:30]:",
                "  try:",
                "   c=open(f).read(300)",
                "   if 'apiVersion:' in c and 'kind:' in c:return True",
                "  except:pass",
                " return False",
                "print(json.dumps({",
                " 'helm':bool(glob.glob('/repo/**/Chart.yaml',recursive=True)),",
                " 'terraform':bool(glob.glob('/repo/**/*.tf',recursive=True)),",
                " 'compose':os.path.exists('/repo/docker-compose.yml') or os.path.exists('/repo/docker-compose.yaml'),",
                " 'kubernetes':_k8s(),",
                "}))",
            ])
            _b64  = base64.b64encode(_script.encode()).decode()
            _expr = f"exec(__import__('base64').b64decode(b'{_b64}').decode())"
            _ansi_re = re.compile(r'\x1b(?:\[[0-9;?]*[A-Za-z]|[^\[])')
            try:
                res = await loop.run_in_executor(
                    None, lambda: vcs.exec(["python3", "-c", _expr], timeout=25)
                )
                raw = re.sub(r'[\x00-\x1f\x7f]', '', _ansi_re.sub("", res.stdout or "")).strip()
                js = raw.find("{")
                if js != -1:
                    data = json.loads(raw[js:])
                    has_helm_chart           = bool(data.get("helm"))
                    has_terraform            = bool(data.get("terraform"))
                    has_compose              = bool(data.get("compose"))
                    has_kubernetes_manifests = bool(data.get("kubernetes"))
            except Exception as exc:
                logger.warning("[code_intelligence] iac_flags detect failed: %s", exc)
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
            payload = base64.b64encode(script.encode()).decode()
            write_expr = (
                f"open('{path}','wb')"
                f".write(__import__('base64').b64decode(b'{payload}'))"
            )
            await loop.run_in_executor(
                None, lambda: vcs.exec(["python3", "-c", write_expr], timeout=15)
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
            "  data=base64.b64encode(open(f,'rb').read()).decode()",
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
            joined base64 didn't match the declared length, or the b64 decode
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
                            out[name] = base64.b64decode(joined).decode()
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
                    chunk = re.sub(r'[^A-Za-z0-9+/=]', '', chunk)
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
                    "import base64,os,sys,json",
                    f"names={json.dumps(sorted(failed))}",
                    "w=sys.stdout.write",
                    "for name in names:",
                    " path=os.path.join('/tmp/k8s', name)",
                    " try:",
                    "  data=base64.b64encode(open(path,'rb').read()).decode()",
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
        """Read K8s manifests already present in the repo (k8s/, kubernetes/,
        manifests/, kube/, deploy/, plus any *.yaml that looks like a manifest).
        Uses the same one-exec chunked-read pattern as _run_kompose to survive
        the WebSocket byte-corruption issue.

        Returns {basename: yaml_content}.  Filenames are basenames only — if
        the repo has duplicates across directories the last one wins, which is
        fine for the iac_generator's purposes (it iterates content, not paths).
        """
        loop = asyncio.get_running_loop()

        # ── Helpers (mirror those in _run_kompose) ─────────────────────────────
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
            payload = base64.b64encode(script.encode()).decode()
            write_expr = (
                f"open('{path}','wb')"
                f".write(__import__('base64').b64decode(b'{payload}'))"
            )
            await loop.run_in_executor(
                None, lambda: vcs.exec(["python3", "-c", write_expr], timeout=15)
            )
            res = await loop.run_in_executor(
                None, lambda: vcs.exec(["python3", path], timeout=timeout)
            )
            return res.stdout or ""

        run_script = "\n".join([
            "import base64,glob,os,sys",
            "dirs=['k8s','kubernetes','manifests','kube','deploy']",
            "paths=set()",
            "for d in dirs:",
            " for ext in ('yaml','yml'):",
            "  paths.update(glob.glob('/repo/'+d+'/**/*.'+ext, recursive=True))",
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
            "  data=base64.b64encode(open(f,'rb').read()).decode()",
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
                            out[name] = base64.b64decode(joined).decode()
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
                    chunk = re.sub(r'[^A-Za-z0-9+/=]', '', chunk)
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
            stdout = await _run_py(run_script, path="/tmp/k8s_collect.py", timeout=180)
            raw = _clean(stdout)
            if "!END" not in raw:
                logger.warning(
                    "[code_intelligence] existing_k8s: missing END marker (stdout_len=%d)",
                    len(raw),
                )
                return {}

            manifests, failed = _parse_chunks(raw)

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
    ) -> ArchitectureReport:
        """Build ArchitectureReport deterministically from pre-computed inputs."""
        from backend.shared.schemas.pipeline_state import (
            ServiceInfo, ServiceEdge, ExternalService, ExternalServiceType,
            ServiceWorkloadProfile, WorkloadType,
            StorageSpec, ConfigSpec, IngressRoute, NodeAffinitySpec, SecuritySpec,
        )

        svc_paths: dict[str, str] = tool_artifacts.get("service_paths") or {}

        # ── 1. Services ────────────────────────────────────────────────────────
        new_services: list[ServiceInfo] = []
        covered: set[str] = set()
        for svc_name, det in (parsed_service_data or {}).items():
            new_services.append(ServiceInfo(
                name=svc_name,
                path=det.get("path") or svc_paths.get(svc_name, svc_name),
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

        # ── 2. Architecture type ───────────────────────────────────────────────
        arch_type = self._normalize_architecture_type("", len(new_services))

        # ── 3. has_compose / has_dockerfile / build_tool ──────────────────────
        dockerfile_map = tool_artifacts.get("dockerfile_map") or {}
        has_compose    = bool(tool_artifacts.get("service_names"))
        has_dockerfile = bool(dockerfile_map) or has_compose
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

        # ── 6. Languages ───────────────────────────────────────────────────────
        _NON_LANGUAGES = {
            "dockerfile", "makefile", "jinja", "cmake", "shell", "batchfile",
            "css", "scss", "less", "html", "svg", "yaml", "json", "toml",
            "markdown", "text", "nix", "hcl", "terraform",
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

        # ── 10. Exposed ports (backfill with language defaults) ────────────────
        _DEFAULT_PORT: dict[str, int] = {
            "Go": 8080, "Python": 8080, "TypeScript": 3000, "JavaScript": 3000,
            "Java": 8080, "Kotlin": 8080, "C#": 8080, "Rust": 8080,
            "PHP": 80, "Ruby": 3000, "Elixir": 4000,
        }
        _backfilled: list[ServiceInfo] = []
        for svc in new_services:
            if not svc.exposed_ports and svc.language in _DEFAULT_PORT:
                svc = svc.model_copy(update={"exposed_ports": [_DEFAULT_PORT[svc.language]]})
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
        for svc in new_services:
            _nl   = svc.name.lower()
            _lang = svc.language or ""
            if   any(_w in _nl for _w in _MEM_KW):  _wtype = WorkloadType.MEMORY_BOUND
            elif any(_w in _nl for _w in _IO_KW):   _wtype = WorkloadType.IO_BOUND
            elif any(_w in _nl for _w in _CPU_KW):  _wtype = WorkloadType.CPU_BOUND
            elif _lang in _LANG_CPU:                 _wtype = WorkloadType.CPU_BOUND
            elif _lang in _LANG_IO:                  _wtype = WorkloadType.IO_BOUND
            else:                                    _wtype = WorkloadType.BALANCED

            _ind        = _in_deg.get(svc.name, 0)
            _outd       = _out_deg.get(svc.name, 0)
            _crit       = _crit_in.get(svc.name, 0)
            _qps        = _qps_in.get(svc.name, 0.0)
            _crit_score = round(_crit / max(_ind, 1), 2)
            _replicas   = 3 if _qps >= 50 else 2 if _qps >= 15 else 1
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
                estimated_qps=max(_qps, 5.0),
                in_degree=_ind, out_degree=_outd,
                criticality_score=_crit_score,
                is_bottleneck=_ind >= 5, is_hot_path=_crit_score >= 0.5,
                recommended_replicas=_replicas, recommended_cpu=_cpu,
                recommended_memory=_mem, notes="",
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
        storage_specs: list[StorageSpec] = []
        existing_storage: set[str] = set()
        for ext in ext_svcs:
            if ext.name in existing_storage:
                continue
            _stype = str(ext.type.value if hasattr(ext.type, "value") else ext.type).lower()
            if _stype in _EXT_STORAGE:
                _mp, _sz, _sc, _am = _EXT_STORAGE[_stype]
                _mp = _SERVICE_STORAGE_PATHS.get(ext.name.lower(), _mp)
                storage_specs.append(StorageSpec(
                    service_name=ext.name, mount_path=_mp, size=_sz,
                    storage_class=_sc, access_mode=_am,
                    retention_on_delete=(_stype == "database"),
                ))
                existing_storage.add(ext.name)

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
        if not health_endpoint:
            health_endpoint = "/health"

        # ── 15. API gateway detection ──────────────────────────────────────────
        _PROXY_NAME_HINTS = {"proxy", "gateway", "router", "ingress", "edge", "lb"}
        _GW_KEYWORDS: list[tuple[str, str]] = [
            ("envoy", "envoy"), ("traefik", "traefik"), ("kong", "kong"),
            ("istio", "istio"), ("nginx", "nginx"),
        ]
        api_gateway_enabled = False
        api_gateway_type    = ""
        for svc in new_services:
            _name_lc  = svc.name.lower()
            _is_proxy = any(h in _name_lc for h in _PROXY_NAME_HINTS)
            _haystack = f"{_name_lc} {svc.entry_point} {svc.start_command}".lower()
            if _is_proxy and parsed_service_data and svc.name in parsed_service_data:
                _haystack += " " + parsed_service_data[svc.name].get("dockerfile", "").lower()
            for _kw, _gw in _GW_KEYWORDS:
                if _kw in _name_lc or (_is_proxy and _kw in _haystack):
                    api_gateway_enabled = True
                    api_gateway_type    = _gw
                    break
            if api_gateway_enabled:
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

        # ── 19. HPA / single-service dockerfile_path ──────────────────────────
        enable_hpa      = any(p.recommended_replicas >= 2 for p in workload_profiles)
        dockerfile_path = next(iter(dockerfile_map.values()), "") if len(new_services) == 1 else ""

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
            required_env_vars         = sorted(required_env_vars),
            Optional_env_vars         = sorted(optional_env_vars),
            exposed_ports             = exposed_ports,
            external_services         = ext_svcs,
            entry_point               = entry_point,
            start_command             = start_command,
            build_command             = build_command,
            build_output_dir          = build_output_dir,
            health_endpoint           = health_endpoint,
            health_port               = 0,
            test_command              = None,
            test_framework            = None,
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
            base_image                = "",
            dockerfile_path           = dockerfile_path,
            compose_path              = compose_path,
            healthcheck_path          = "",
            volume_mounts             = [],
            storage_specs             = storage_specs,
            config_specs              = config_specs,
            ingress_routes            = ingress_routes,
            security_specs            = SecuritySpec(),
            node_affinity_specs       = node_affinity_specs,
            container_registry        = "nephelixacr.azurecr.io",
            image_pull_policy         = "IfNotPresent",
            api_gateway_enabled       = api_gateway_enabled,
            api_gateway_type          = api_gateway_type,
            api_gateway_domain        = "",
            enable_hpa                = enable_hpa,
            hpa_target_cpu_percent    = 80,
            hpa_target_memory_percent = 70,
            hpa_min_replicas          = 1,
            hpa_max_replicas          = 10,
        )
if __name__ == "__main__":
    async def main():
        agent = CodeIntelligenceAgent()

        state = PipelineState(
            repo_url="https://github.com/open-telemetry/opentelemetry-demo",
            run_id=str(uuid4()),
            user_id="test_user"
        )

        result = await agent._execute(state)
        from pathlib import Path
        Path("output.txt").write_text(str(result), encoding="utf-8")

    asyncio.run(main())
