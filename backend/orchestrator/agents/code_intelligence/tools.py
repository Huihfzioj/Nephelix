import os
import re
import json
import fnmatch
import asyncio
import logging
from langchain_core.tools import tool
from backend.vcs_adapter.base import BaseVCSAdapter
from typing import Any

logger = logging.getLogger(__name__)

# ── manifest files that reveal language / framework / deps ──────────────────
MANIFEST_PATTERNS = {
    "python":     ["requirements.txt", "pyproject.toml", "setup.py", "setup.cfg", "Pipfile"],
    "node":       ["package.json"],
    "java":       ["pom.xml", "build.gradle", "build.gradle.kts"],
    "go":         ["go.mod"],
    "ruby":       ["Gemfile"],
    "rust":       ["Cargo.toml"],
    "php":        ["composer.json"],
    "dotnet":     ["*.csproj", "*.fsproj", "*.sln"],
}

# ── entrypoint heuristics ───────────────────────────────────────────────────
ENTRYPOINT_FILES = [
    "main.py", "app.py", "server.py", "wsgi.py", "asgi.py",
    "main.go", "main.rs", "index.js", "index.ts", "server.js",
    "Procfile", "cmd/*/main.go",
]

CI_PATHS = [
    ".github/workflows",
    ".circleci/config.yml",
    "Jenkinsfile",
    ".gitlab-ci.yml",
    ".travis.yml",
    "azure-pipelines.yml",
    ".buildkite/pipeline.yml",
]

def build_tools(repo_url: str, vcs: BaseVCSAdapter):


    @tool
    async def get_repo_overview() -> str:
        """Get repository metadata: name, description, languages, fork status."""
        meta = await vcs.get_repo_meta(repo_url)
        return json.dumps({
            "name":           meta.name,
            "description":    meta.description or "no description",
            "topics":         meta.topics or [],
            "default_branch": meta.default_branch,
            "languages":      meta.languages or {},
            "is_fork":        meta.is_fork,
        })

    @tool
    async def list_files(path: str = "") -> str:
        """
        List all files under a path in the repository.
        Use this to understand the project structure before reading any files.
        Pass an empty string to list the repo root.

        Args:
            path: subdirectory to list, empty string for repo root
        """
        files = await vcs.list_files(repo_url, path)
        if not files:
            return f"No files found under path: '{path}'"
        return "\n".join(f.path for f in files)


    @tool
    async def read_file(path: str) -> str:
        """
        Read a single file from the repository by its path relative to repo root.
        Use for: Dockerfiles, docker-compose.yml, CI/CD configs, Procfiles,
        dependency manifests, and entry point source files.
        Limit calls to files directly relevant to the analysis.

        Args:
            path: relative path from repo root e.g. "app.py",
                  "Dockerfile", ".github/workflows/ci.yml"
        """
        content = await vcs.read_file(repo_url, path)
        if content:
            return content[:4000]

        # Many repos nest sources under src/; retry with that prefix before giving up.
        if not path.startswith("src/"):
            alt_path = f"src/{path}"
            content = await vcs.read_file(repo_url, alt_path)
            if content:
                logger.debug("[read_file] resolved %s → %s", path, alt_path)
                return content[:4000]

        return f"File not found: {path}"


    @tool
    async def find_env_var_declarations(source_file: str) -> str:
        """
        Scan a single source file for environment variable references:
        os.getenv, os.environ, process.env, os.Getenv, ENV[], System.getenv.
        Call this on the main entry point file once you have identified it.

        Args:
            source_file: relative path to the file to scan e.g. "app.py"
        """
        content = await vcs.read_file(repo_url, source_file)
        if not content:
            return f"File not found: {source_file}"


        patterns = [
            r'os\.getenv\(["\']([A-Z][A-Z0-9_]+)["\']',
            r'os\.environ\[["\']([A-Z][A-Z0-9_]+)["\']',
            r'os\.environ\.get\(["\']([A-Z][A-Z0-9_]+)["\']',
            r'process\.env\.([A-Z][A-Z0-9_]+)',
            r'os\.Getenv\("([A-Z][A-Z0-9_]+)"\)',
            r'ENV\[["\']([A-Z][A-Z0-9_]+)["\']',
            r'std::env::var\("([A-Z][A-Z0-9_]+)"\)',
            r'System\.getenv\("([A-Z][A-Z0-9_]+)"\)',
        ]
        found: set[str] = set()
        for pat in patterns:
            found.update(re.findall(pat, content))


        if not found:
            return f"No environment variable declarations found in {source_file}"
        return json.dumps(sorted(found))


    @tool
    async def search_files(pattern: str = "**/*") -> str:
        """
        Search for files by filename glob pattern.
        Use this to check whether specific files exist before reading them.
        Always call this before read_file to confirm a file exists.

        Call separately for each pattern — do not combine patterns.

        Examples:
          search_files("Dockerfile")
          search_files("docker-compose.yml")
          search_files("requirements.txt")
          search_files("*.tf")
          search_files("Chart.yaml")
          search_files(".github/workflows/*.yml")
          search_files(".gitlab-ci.yml")
          search_files("Jenkinsfile")
          search_files("azure-pipelines.yml")
          search_files(".circleci/config.yml")

        Args:
            pattern: glob pattern e.g. "*.py", "Dockerfile", "**/*.yml"
        """
        files = await vcs.find_files(repo_url, pattern)
        if not files:
            return f"No files matched pattern: {pattern}"
        return "\n".join(f.path for f in files)


    @tool
    async def search_code(pattern: str) -> str:
        """
        Search file contents across the repository using a regex pattern (grep).
        Use for finding: ports, framework usage, start commands, env var references,
        CI/CD deployment targets (docker push, kubectl apply, helm upgrade).

        Examples:
          search_code("app\\.run\\(port=|uvicorn\\.run\\(")
          search_code("os\\.getenv|os\\.environ|process\\.env")
          search_code("FastAPI|Flask|Django|Express|Spring")
          search_code("docker push|kubectl apply|helm upgrade")

        Args:
            pattern: extended regex pattern
        """
        if getattr(vcs, "clone_succeeded", False):
            # Sandbox available — grep inside the container off the event loop
            loop = asyncio.get_event_loop()
            results = await loop.run_in_executor(None, vcs.grep_repo, pattern)
        else:
            # No sandbox — GitHub API code search (returns matching file paths only,
            # not line content, since the API doesn't support full regex grep)
            logger.warning(
                "[search_code] sandbox not available, falling back to GitHub API "
                "keyword search — regex patterns are not supported"
            )
            results = await vcs.search_code_api(repo_url, pattern)


        if not results:
            return f"No matches found for pattern: {pattern}"
        return "\n".join(results)


    @tool
    async def get_dependencies() -> str:
        """
        Run Syft SBOM analysis on the cloned repository.
        Returns all detected packages with exact versions across any ecosystem:
        Python (pip/poetry/conda), Node.js (npm/yarn), Go, Rust, Java, Ruby, .NET.

        Use this as the primary source for:
          - dependencies (the packages the project uses)
          - runtime_versions (look for python, node, go entries)
          - frameworks (look for flask, django, fastapi, express, spring, etc.)

        Only available when the repository has been cloned into the sandbox.
        If it returns an error, fall back to read_file on manifest files.
        """
        if not getattr(vcs, "clone_succeeded", False):
            return (
                "Syft not available: repository not cloned into sandbox. "
                "Fall back to read_file on requirements.txt, package.json, etc."
            )


        loop = asyncio.get_event_loop()
        sbom = await loop.run_in_executor(None, vcs.run_syft)


        packages = sbom.get("packages", [])
        if not packages:
            return (
                "Syft found no packages. "
                "Fall back to read_file on manifest files (requirements.txt, "
                "pyproject.toml, package.json, go.mod, Cargo.toml, etc.)"
            )

        # run_syft() already caps at _PER_TYPE_CAP=10 per ecosystem before returning,
        # so packages here has at most 10 entries per ecosystem type.
        n_types = len({p.get("type", "") for p in packages})
        logger.info("[get_dependencies] returning %d packages (%d types)", len(packages), n_types)
        return json.dumps(packages)

    @tool
    async def analyze_concurrency_patterns() -> str:
        """
        Detect concurrency and threading patterns that determine compute scaling needs.
        Look for: threading, async/await, coroutines, parallelization libraries,
        thread pools, process pools, event loops, reactor patterns.

        Returns findings on:
        - Async patterns (asyncio, aiohttp, trio, tokio, etc.)
        - Thread patterns (concurrent.futures, threading module, pthreads)
        - Process parallelization (multiprocessing, forking, process pools)
        - Reactive patterns (RxPython, RxJS, reactive streams)
        - GPU/CUDA patterns (torch, tensorflow GPU usage)
        """
        if not getattr(vcs, "clone_succeeded", False):
            return "Concurrency analysis unavailable: repository not cloned"

        patterns = {
            "async_await": r"async\s+def|await\s+|asyncio\.",
            "threading": r"from\s+threading|import\s+threading|Thread\(|Lock\(|RLock\(",
            "multiprocessing": r"from\s+multiprocessing|import\s+multiprocessing|Process\(|Pool\(",
            "concurrent_futures": r"from\s+concurrent|ThreadPoolExecutor|ProcessPoolExecutor",
            "event_loop": r"asyncio\.run|asyncio\.get_event_loop|loop\.run_until_complete",
            "reactive": r"rx\.|RxPython|RxJS|reactive",
            "gpu_compute": r"cuda|\.gpu\(\)|\.to\(device|@jit|torch|tensorflow",
            "celery_tasks": r"@celery\.task|@shared_task|celery\.signature",
            "actor_model": r"from\s+pydantic_actor|from\s+ray|@ray\.remote",
        }

        findings = {}
        loop = asyncio.get_event_loop()
        for pattern_type, regex in patterns.items():
            results = await loop.run_in_executor(None, vcs.grep_repo, regex)
            if results:
                findings[pattern_type] = len(results)

        if not findings:
            findings["note"] = "No explicit concurrency patterns detected - likely synchronous"

        return json.dumps(findings)

    @tool
    async def analyze_database_patterns() -> str:
        """
        Analyze database interaction patterns to determine data tier requirements.
        Looks for: ORM usage, query complexity, transaction patterns,
        bulk operations, connection pooling, caching strategies.

        Returns findings on:
        - ORM/query builders (SQLAlchemy, Django ORM, Sequelize, etc.)
        - Query patterns (N+1 queries, batch queries, stored procedures)
        - Transaction handling (ACID, eventual consistency patterns)
        - Database types (SQL, NoSQL, in-memory stores)
        - Connection pooling and management
        - Schema migration tools
        - Caching layers (Redis, Memcached)
        """
        patterns = {
            "sqlalchemy": r"from\s+sqlalchemy|import\s+sqlalchemy|Session\(|query\(",
            "orm_usage": r"\.all\(\)|\.filter|\.select|\.where|join\(",
            "transactions": r"@transaction\.atomic|begin\(|commit\(|rollback\(",
            "bulk_operations": r"bulk_create|bulk_update|bulk_delete|executemany",
            "connection_pool": r"pool_size|max_overflow|pool_recycle|QueuePool",
            "redis_cache": r"from\s+redis|import\s+redis|redis\.Redis|@cache|cache\.get",
            "memcached": r"from\s+pymemcache|import\s+memcache|Memcached",
            "mongodb": r"from\s+pymongo|import\s+pymongo|db\[|Collection\(",
            "postgres": r"psycopg|postgresql|postgres:",
            "mysql": r"mysql|pymysql|mysqlconnector",
        }

        findings = {}
        loop = asyncio.get_event_loop()
        for db_type, regex in patterns.items():
            results = await loop.run_in_executor(None, vcs.grep_repo, regex)
            if results:
                findings[db_type] = len(results)

        return json.dumps(findings)

    @tool
    async def analyze_io_patterns() -> str:
        """
        Detect I/O-bound characteristics (network, file, external API calls).
        Determines if workload is CPU-bound or I/O-bound for scaling decisions.

        Returns findings on:
        - HTTP client libraries and call patterns
        - File I/O (size handling, streaming)
        - External service dependencies
        - Request/response serialization (JSON, protobuf, msgpack)
        - Event streaming (Kafka, RabbitMQ, SNS, Pub/Sub)
        - S3/blob storage access patterns
        """
        patterns = {
            "http_clients": r"requests\.|httpx\.|aiohttp\.|urllib|requests\.Session",
            "rest_calls": r"\.get\(|\.post\(|\.put\(|\.delete\(|\.patch\(",
            "file_io": r"open\(|\.read\(|\.write\(|\.readlines|\.writelines",
            "streaming": r"stream=True|chunk_size|iter_content|streaming_body",
            "s3_access": r"boto3|s3\.|\.put_object|\.get_object|\.list_objects",
            "kafka": r"from\s+kafka|KafkaProducer|KafkaConsumer",
            "rabbitmq": r"pika\.|amqp|RabbitMQ|rabbit://",
            "gcp_pubsub": r"google\.cloud\.pubsub|pubsub_v1",
            "aws_sqs": r"boto3|sqs\.|send_message|receive_message",
            "serialization": r"json\.dumps|json\.loads|pickle|msgpack|protobuf",
        }

        findings = {}
        loop = asyncio.get_event_loop()
        for io_type, regex in patterns.items():
            results = await loop.run_in_executor(None, vcs.grep_repo, regex)
            if results:
                findings[io_type] = len(results)

        return json.dumps(findings)

    @tool
    async def analyze_state_management() -> str:
        """
        Determine if application is stateless or stateful, affecting scaling strategy.
        Looks for: session storage, distributed caching, in-memory state,
        sticky sessions, session affinity requirements.

        Returns findings on:
        - Session storage (Redis, Memcached, database, in-memory)
        - State machine patterns (workflow engines, state bags)
        - In-memory caches
        - Distributed state coordination (etcd, Zookeeper, DynamoDB)
        - File system dependencies
        """
        patterns = {
            "session_redis": r"from\s+flask_session|RedisSessionInterface|session_redis",
            "session_stores": r"session\[|SESSION|request\.session",
            "in_memory_cache": r"@lru_cache|@cache|cachetools|functools\.lru_cache",
            "distributed_cache": r"memcached|redis|Couchbase",
            "state_machine": r"from\s+transitions|from\s+statemachine|@state_machine",
            "workflow_engine": r"celery|Airflow|Prefect|Dagster|conductor",
            "file_system_state": r"with\s+open\(|\.readfile|\.writefile|\.mkdir",
            "local_storage": r"dict\[|{}|cache\s*=|_cache\s*=",
        }

        findings = {}
        loop = asyncio.get_event_loop()
        for state_type, regex in patterns.items():
            results = await loop.run_in_executor(None, vcs.grep_repo, regex)
            if results:
                findings[state_type] = len(results)

        return json.dumps(findings)

    @tool
    async def analyze_memory_cpu_characteristics() -> str:
        """
        Detect CPU-intensive vs memory-intensive workload patterns.
        Helps determine compute tier (burstable, standard, memory-optimized, compute-optimized).

        Returns findings on:
        - Numerical computations (NumPy, SciPy, TensorFlow, PyTorch)
        - Data processing (Pandas, Polars, Dask)
        - Compression/decompression
        - Cryptography operations
        - Image/video processing
        - ML model inference
        - Heavy string manipulation
        """
        patterns = {
            "numpy_scipy": r"import\s+numpy|import\s+scipy|np\.|scipy\.",
            "pandas_polars": r"import\s+pandas|import\s+polars|pd\.|pl\.",
            "tensorflow": r"import\s+tensorflow|from\s+tensorflow|tf\.",
            "pytorch": r"import\s+torch|from\s+torch|torch\.",
            "sklearn": r"from\s+sklearn|import\s+sklearn",
            "image_processing": r"from\s+PIL|OpenCV|cv2|pillow",
            "compression": r"gzip|brotli|zlib|lz4|snappy",
            "cryptography": r"from\s+cryptography|hashlib|hmac\.new",
            "regex_operations": r"re\.compile|regex\.|pattern\.",
            "dask_parallelization": r"from\s+dask|import\s+dask|dask\.",
        }

        findings = {}
        loop = asyncio.get_event_loop()
        for workload_type, regex in patterns.items():
            results = await loop.run_in_executor(None, vcs.grep_repo, regex)
            if results:
                findings[workload_type] = len(results)

        return json.dumps(findings)

    @tool
    async def analyze_storage_requirements() -> str:
        """
        Estimate storage tier requirements (object storage, block storage, databases).
        Looks for: file upload handling, temporary file creation, logging patterns,
        artifact storage, data retention policies.

        Returns findings on:
        - S3/object storage usage patterns
        - Temporary file creation
        - Log aggregation (ELK, CloudWatch, Stackdriver)
        - Database size patterns
        - Media/asset handling
        - Archive patterns
        """
        patterns = {
            "s3_storage": r"boto3|s3\.|put_object|get_object|multipart",
            "file_uploads": r"request\.files|multipart|FormData|upload",
            "temp_files": r"tempfile|tmp/|temp_dir|TemporaryDirectory",
            "logging": r"logging\.FileHandler|rotating.File|cloudwatch|stackdriver|elk",
            "database_models": r"class.*Model|@dataclass|@entity|schema\.",
            "archives": r"tarfile|zipfile|\.tar|\.zip|\.gz",
            "blob_storage": r"blob\.|azure\.storage|gcs|cloud\.storage",
        }

        findings = {}
        loop = asyncio.get_event_loop()
        for storage_type, regex in patterns.items():
            results = await loop.run_in_executor(None, vcs.grep_repo, regex)
            if results:
                findings[storage_type] = len(results)

        return json.dumps(findings)

    @tool
    async def extract_ast_facts(service_path: str = "") -> str:
        """
        Run a tree-sitter AST pass over a service directory and return
        structured facts: entry points, frameworks, env vars (split into
        required vs optional based on whether a default arg is present),
        port literals, and cloud SDK references.

        V1 supports Python.  When tree-sitter is unavailable (e.g. the
        sandbox failed to install tree-sitter-languages), returns
        {"tree_sitter_available": false} and the caller should fall back to
        the regex-based scanners.

        Args:
            service_path: relative path from repo root, e.g. "apps/api".
                          Empty string means the repo root.
        """
        if not getattr(vcs, "clone_succeeded", False):
            return json.dumps({
                "tree_sitter_available": False,
                "services": {},
                "note": "AST extraction requires a cloned sandbox.",
            })

        loop = asyncio.get_event_loop()
        doc = await loop.run_in_executor(
            None, vcs.run_ast_extract, [service_path or "."]
        )
        return json.dumps(doc)

    @tool
    async def discover_services() -> str:
        """
        Discover deployable service roots without relying on docker-compose.

        Fuses, in priority order:
          1. Workspace declarations (pnpm-workspace, package.json#workspaces,
             lerna.json, nx.json, turbo.json, go.work, Cargo.toml [workspace],
             root pom.xml <modules>, settings.gradle includes, *.sln)
          2. Language manifests anywhere in the tree (package.json,
             pyproject.toml, requirements.txt, go.mod, Cargo.toml, pom.xml,
             build.gradle*, Gemfile, composer.json, mix.exs, *.csproj/*.fsproj)
          3. Dockerfiles
          4. Conventional layouts (cmd/<name>/main.go, services/*, apps/*,
             packages/*)

        Returns JSON: {
          "discovered_services": [
            {"name": str, "path": str, "sources": [str],
             "manifest_files": [str], "has_dockerfile": bool,
             "language_hint": str},
            ...
          ],
          "monorepo_kind": str,
          "service_count": int,
          "discovery_confidence": "high" | "medium" | "low"
        }

        Complementary to extract_service_definitions: when both run, the agent
        layer unions the candidates keyed by directory path.
        """
        # ── Manifest → language map ───────────────────────────────────────────
        MANIFEST_TO_LANG = {
            "package.json":     "node",
            "pyproject.toml":   "python",
            "requirements.txt": "python",
            "setup.py":         "python",
            "setup.cfg":        "python",
            "Pipfile":          "python",
            "go.mod":           "go",
            "Cargo.toml":       "rust",
            "pom.xml":          "java",
            "build.gradle":     "java",
            "build.gradle.kts": "java",
            "Gemfile":          "ruby",
            "composer.json":    "php",
            "mix.exs":          "elixir",
        }
        DOTNET_PROJECT_EXTS = (".csproj", ".fsproj", ".vbproj")
        # Directories whose contents are never deployable services.
        EXCLUDED_DIR_TOKENS = (
            "/node_modules/", "/vendor/", "/.venv/", "/venv/", "/.git/",
            "/__pycache__/", "/target/", "/dist/", "/build/", "/.tox/",
            "/.next/", "/.nuxt/", "/.gradle/", "/.idea/", "/.mvn/",
            "/site-packages/", "/.pytest_cache/", "/out/", "/bin/", "/obj/",
        )

        def _excluded(path: str) -> bool:
            return any(tok in "/" + path.replace("\\", "/") for tok in EXCLUDED_DIR_TOKENS)

        # ── One-shot file listing ─────────────────────────────────────────────
        try:
            all_files = await vcs.list_files(repo_url, "")
        except Exception as exc:
            return json.dumps({
                "discovered_services": [],
                "monorepo_kind": "none",
                "service_count": 0,
                "discovery_confidence": "low",
                "error": f"list_files failed: {type(exc).__name__}",
            })

        all_paths = [f.path.replace("\\", "/") for f in all_files]
        all_dirs: set[str] = set()
        for p in all_paths:
            d = os.path.dirname(p)
            while d:
                all_dirs.add(d)
                d = os.path.dirname(d)
        all_dirs.add("")  # root

        # ── Candidate registry keyed by directory path ────────────────────────
        candidates: dict[str, dict[str, Any]] = {}

        # Path leaf names that almost never identify a service.  When we
        # land on one, walk up until we hit a meaningful parent.
        # Real-world hit: microservices-demo's `src/cartservice/src/` →
        # leaf "src" became the service name, leaving the cart service
        # nameless and downstream (image plans, node affinity, edges)
        # all using "src" as the identifier.
        _GENERIC_LEAVES = {
            "src", "lib", "app", "server", "service", "main", "cmd",
            "internal", "pkg", "client", "core",
        }

        def _name_from_path(path: str) -> str:
            if path in ("", ".", "/"):
                return "root"
            parts = [p for p in path.replace("\\", "/").split("/") if p]
            # Walk leaf → root, take the first non-generic segment.
            for seg in reversed(parts):
                if seg.lower() not in _GENERIC_LEAVES:
                    return seg
            # All segments were generic — fall back to leaf so the service
            # at least has a name.  Cannot dedup, but no worse than before.
            return parts[-1] if parts else "root"

        def _add(path: str, *, source: str, name: str = "",
                 manifest: str = "", language: str = "",
                 has_dockerfile: bool = False) -> None:
            path = path.strip("/").replace("\\", "/") or "."
            info = candidates.setdefault(path, {
                "path": path,
                "name": "",
                "sources": [],
                "manifest_files": [],
                "has_dockerfile": False,
                "language_hint": "",
            })
            if not info["name"]:
                # If the caller passed a name that's itself generic
                # (e.g. `os.path.basename("src/cartservice/src")` == "src"),
                # walk the path to find a meaningful identifier.  This is
                # the single source of truth for service naming and
                # protects every caller of `_add` automatically.
                if name and name.lower() not in _GENERIC_LEAVES:
                    info["name"] = name
                else:
                    info["name"] = _name_from_path(path)
            if source and source not in info["sources"]:
                info["sources"].append(source)
            if manifest and manifest not in info["manifest_files"]:
                info["manifest_files"].append(manifest)
            if language and not info["language_hint"]:
                info["language_hint"] = language
            if has_dockerfile:
                info["has_dockerfile"] = True

        # ── Workspace pattern expansion against the directory set ─────────────
        def _expand(pattern: str, base: str = "") -> list[str]:
            pat = pattern.strip().strip("'\"").rstrip("/").replace("\\", "/")
            if base:
                pat = f"{base.rstrip('/')}/{pat}" if not pat.startswith(base) else pat
            if any(ch in pat for ch in "*?["):
                return sorted(d for d in all_dirs if d and fnmatch.fnmatch(d, pat))
            return [pat] if pat in all_dirs else []

        # ── 1. Workspace declarations ─────────────────────────────────────────
        workspace_roots: set[str] = set()  # parent manifests that delegate to members
        monorepo_kind = "none"

        async def _read(p: str) -> str:
            try:
                return await vcs.read_file(repo_url, p) or ""
            except Exception:
                return ""

        # pnpm-workspace.yaml
        if "pnpm-workspace.yaml" in all_paths:
            content = await _read("pnpm-workspace.yaml")
            patterns: list[str] = []
            in_pkgs = False
            for raw in content.splitlines():
                stripped = raw.strip()
                if stripped.startswith("packages:"):
                    in_pkgs = True
                    continue
                if in_pkgs:
                    if stripped.startswith("- "):
                        patterns.append(stripped[2:].strip().strip("'\""))
                    elif stripped and not raw.startswith((" ", "\t")):
                        break
            for pat in patterns:
                for d in _expand(pat):
                    _add(d, source="workspace", name=os.path.basename(d))
            if patterns:
                monorepo_kind = "pnpm"

        # root package.json with "workspaces"
        if "package.json" in all_paths:
            content = await _read("package.json")
            try:
                data = json.loads(content)
            except Exception:
                data = {}
            ws = data.get("workspaces") if isinstance(data, dict) else None
            ws_patterns: list[str] = []
            if isinstance(ws, list):
                ws_patterns = [str(x) for x in ws]
            elif isinstance(ws, dict):
                ws_patterns = [str(x) for x in (ws.get("packages") or [])]
            if ws_patterns:
                workspace_roots.add(".")
                for pat in ws_patterns:
                    for d in _expand(pat):
                        _add(d, source="workspace", name=os.path.basename(d))
                if monorepo_kind == "none":
                    monorepo_kind = "npm"
            else:
                # No formal `workspaces`.  Two very different shapes share
                # this: (a) orchestration glue (root is tooling-only, real
                # apps live in children) → drop root, keep children; vs
                # (b) classic MERN — the root package.json IS the backend
                # (Express deps + server scripts at root, `frontend/` is a
                # CRA with its own package.json, `backend/` source has NO
                # own manifest).  Dropping (b)'s root deletes the backend
                # and the repo collapses to a 1-service "monolith".
                #
                # Discriminator: does the ROOT package.json itself describe
                # a RUNNABLE SERVER?  If yes it's a deployable backend —
                # keep it (named from package.json `name`, else `backend`
                # when a frontend sibling exists, never the bare "root").
                # Only the no-server-identity case is treated as glue.
                _scripts = (data.get("scripts") or {}) if isinstance(data, dict) else {}
                _scripts_txt = " ".join(str(v) for v in _scripts.values())
                _child_pkgs = {
                    p.split("/", 1)[0] for p in all_paths
                    if p.count("/") == 1 and p.endswith("/package.json")
                }
                _delegates = bool(re.search(
                    r"--prefix\s|\bconcurrently\b|npm-run-all"
                    r"|\bcd\s+[\w./-]+\s*&&|\bpnpm\s+-r\b|\blerna\s+run\b"
                    r"|--workspace[=\s]",
                    _scripts_txt, re.I,
                ))
                _alldeps: dict = {}
                for _dk in ("dependencies", "devDependencies", "peerDependencies"):
                    _dv = data.get(_dk) if isinstance(data, dict) else None
                    if isinstance(_dv, dict):
                        _alldeps.update(_dv)
                _SERVER_DEPS = (
                    "express", "fastify", "koa", "hapi", "@hapi/hapi",
                    "@nestjs/core", "restify", "sails", "@adonisjs/core",
                    "polka", "connect", "@apollo/server", "apollo-server",
                    "@feathersjs/feathers", "hono", "micro", "http-server",
                )
                _root_is_server = (
                    any(any(d == s or d.startswith(s + "/") for s in _SERVER_DEPS)
                        for d in _alldeps)
                    or bool(str((data.get("main") or "")).strip()
                            if isinstance(data, dict) else "")
                    or any(
                        re.search(r"\b(node|nodemon|ts-node|pm2|bun|deno)\b",
                                  str(_scripts.get(_k, "")), re.I)
                        and not re.search(
                            r"--prefix|\bconcurrently\b|npm-run-all|\bcd\s",
                            str(_scripts.get(_k, "")), re.I)
                        for _k in ("start", "serve", "server", "prod",
                                   "main", "start:prod", "dev:server")
                    )
                )

                if _root_is_server:
                    # Root IS the backend → keep it; give it a real name.
                    _pkg_name = ""
                    if isinstance(data, dict):
                        _pkg_name = re.sub(
                            r"[^a-zA-Z0-9-]+", "-",
                            str(data.get("name") or ""),
                        ).strip("-").lower()
                    _has_fe_sibling = bool(_child_pkgs) or any(
                        d in ("frontend", "client", "web", "ui", "app")
                        for d in all_dirs
                    )
                    _root_name = _pkg_name or (
                        "backend" if _has_fe_sibling else "root"
                    )
                    _add(".", source="manifest", name=_root_name,
                         manifest="package.json", language="node")
                elif len(_child_pkgs) >= 2 or (_child_pkgs and _delegates):
                    # Pure orchestration glue (no own server) → drop root,
                    # keep the real child services.
                    workspace_roots.add(".")
                    if monorepo_kind == "none":
                        monorepo_kind = "npm-informal"

        # lerna / nx / turbo (presence + optional packages list)
        for fname, kind in [("lerna.json", "lerna"), ("nx.json", "nx"), ("turbo.json", "turbo")]:
            if fname in all_paths:
                content = await _read(fname)
                try:
                    data = json.loads(content)
                except Exception:
                    data = {}
                for pat in (data.get("packages") or []) if isinstance(data, dict) else []:
                    for d in _expand(str(pat)):
                        _add(d, source="workspace", name=os.path.basename(d))
                if monorepo_kind == "none":
                    monorepo_kind = kind

        # go.work
        if "go.work" in all_paths:
            content = await _read("go.work")
            members: list[str] = []
            in_use = False
            for raw in content.splitlines():
                s = raw.strip()
                if s.startswith("use ("):
                    in_use = True
                    continue
                if in_use:
                    if s == ")":
                        in_use = False
                        continue
                    if s:
                        members.append(s.lstrip("./"))
                elif s.startswith("use "):
                    members.append(s[4:].strip().lstrip("./"))
            for m in members:
                for d in _expand(m):
                    _add(d, source="workspace", name=os.path.basename(d), language="go")
            if members:
                workspace_roots.add(".")
                monorepo_kind = "go"

        # Cargo.toml [workspace] members
        if "Cargo.toml" in all_paths:
            content = await _read("Cargo.toml")
            if "[workspace]" in content:
                m = re.search(r"\[workspace\][\s\S]*?members\s*=\s*\[([^\]]*)\]", content)
                members = []
                if m:
                    members = [s.strip().strip("'\"") for s in m.group(1).split(",") if s.strip()]
                for mem in members:
                    for d in _expand(mem):
                        _add(d, source="workspace", name=os.path.basename(d), language="rust")
                if members:
                    workspace_roots.add(".")
                    monorepo_kind = "cargo"

        # root pom.xml <modules>
        if "pom.xml" in all_paths:
            content = await _read("pom.xml")
            modules_body = re.search(r"<modules>([\s\S]*?)</modules>", content)
            modules = re.findall(r"<module>\s*([^<]+?)\s*</module>", modules_body.group(1)) if modules_body else []
            for m in modules:
                for d in _expand(m.strip()):
                    _add(d, source="workspace", name=os.path.basename(d), language="java")
            if modules:
                workspace_roots.add(".")
                monorepo_kind = "maven"

        # settings.gradle / settings.gradle.kts
        for sfile in ("settings.gradle", "settings.gradle.kts"):
            if sfile in all_paths:
                content = await _read(sfile)
                includes: list[str] = []
                for m in re.finditer(r"include\s*\(?\s*['\"]([^'\"]+)['\"]", content):
                    includes.append(m.group(1).lstrip(":").replace(":", "/"))
                for inc in includes:
                    for d in _expand(inc):
                        _add(d, source="workspace", name=os.path.basename(d), language="java")
                if includes:
                    workspace_roots.add(".")
                    if monorepo_kind == "none":
                        monorepo_kind = "gradle"

        # *.sln (.NET multi-project)
        sln_files = [p for p in all_paths if p.endswith(".sln") and "/" not in p]
        if sln_files:
            content = await _read(sln_files[0])
            # Project lines look like:
            #   Project("{...}") = "Name", "rel\path\Name.csproj", "{...}"
            for m in re.finditer(r'Project\([^)]*\)\s*=\s*"[^"]*"\s*,\s*"([^"]+\.(?:csproj|fsproj|vbproj))"', content):
                proj_path = m.group(1).replace("\\", "/")
                proj_dir = os.path.dirname(proj_path)
                if proj_dir:
                    _add(proj_dir, source="workspace",
                         name=os.path.basename(proj_dir),
                         manifest=os.path.basename(proj_path),
                         language="dotnet")
            if monorepo_kind == "none":
                monorepo_kind = "dotnet"

        # ── 2. Language manifests anywhere in the tree ────────────────────────
        for path in all_paths:
            if _excluded(path):
                continue
            base = os.path.basename(path)
            d = os.path.dirname(path) or "."

            # Skip manifest-source candidates rooted at a known workspace parent
            # (the workspace already enumerated the real members)
            if d in workspace_roots and base in MANIFEST_TO_LANG:
                continue

            if base in MANIFEST_TO_LANG:
                _add(d, source="manifest",
                     name=os.path.basename(d) if d != "." else "root",
                     manifest=base, language=MANIFEST_TO_LANG[base])
            elif base.endswith(DOTNET_PROJECT_EXTS):
                _add(d, source="manifest",
                     name=os.path.basename(d) if d != "." else "root",
                     manifest=base, language="dotnet")

        # ── 3. Dockerfiles ────────────────────────────────────────────────────
        for path in all_paths:
            if _excluded(path):
                continue
            base = os.path.basename(path)
            # Match "Dockerfile", "Dockerfile.prod", "api.Dockerfile", etc.
            if base == "Dockerfile" or base.startswith("Dockerfile.") or base.endswith(".Dockerfile"):
                d = os.path.dirname(path) or "."
                _add(d, source="dockerfile",
                     name=os.path.basename(d) if d != "." else "root",
                     has_dockerfile=True)

        # ── 4. Conventional layouts (Go cmd, services/apps/packages dirs) ─────
        # cmd/<name>/main.go → service rooted at cmd/<name>
        for path in all_paths:
            if _excluded(path):
                continue
            norm = path.replace("\\", "/")
            m = re.match(r"^(?:.*/)?cmd/([^/]+)/main\.go$", norm)
            if m:
                d = os.path.dirname(norm)
                _add(d, source="convention", name=m.group(1), language="go")

        # services/<x>/, apps/<x>/, packages/<x>/ when they contain any source file
        SRC_EXTS = (".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs",
                    ".java", ".kt", ".rb", ".php", ".cs", ".fs", ".ex", ".exs",
                    ".scala", ".swift", ".cpp", ".c", ".cc", ".h", ".hpp")
        for parent in ("services", "apps", "packages"):
            seen_subdirs: set[str] = set()
            for path in all_paths:
                if _excluded(path):
                    continue
                norm = path.replace("\\", "/")
                m = re.match(rf"^{parent}/([^/]+)/", norm)
                if not m:
                    continue
                sub = f"{parent}/{m.group(1)}"
                if sub in seen_subdirs or sub in candidates:
                    continue
                if norm.endswith(SRC_EXTS):
                    seen_subdirs.add(sub)
                    _add(sub, source="convention", name=m.group(1))

        # ── Post-filter ───────────────────────────────────────────────────────
        # Drop the root candidate when a workspace root delegated to members
        # AND ≥1 member candidate exists (root is tooling-only).
        if "." in candidates and "." in workspace_roots:
            non_root = [p for p in candidates if p != "."]
            if non_root:
                candidates.pop(".", None)

        # Drop pure-convention candidates if they have no manifest or Dockerfile
        # AND a sibling at the same parent has stronger signals — avoids noise
        # from generic apps/utils dirs.  (Conservative: only drop when the
        # candidate has exactly one source = "convention".)
        to_drop: list[str] = []
        for path, info in candidates.items():
            if info["sources"] == ["convention"] and not info["manifest_files"] and not info["has_dockerfile"]:
                # Keep cmd/<name> conventions — they're authoritative in Go
                if path.startswith("cmd/") or "/cmd/" in path:
                    continue
                # Drop only when a parent-level workspace already enumerated siblings
                parent = os.path.dirname(path)
                siblings = [p for p in candidates if p != path and os.path.dirname(p) == parent]
                stronger = any(
                    "workspace" in candidates[s]["sources"] or "manifest" in candidates[s]["sources"]
                    for s in siblings
                )
                if stronger:
                    to_drop.append(path)
        for p in to_drop:
            candidates.pop(p, None)

        # ── Confidence ────────────────────────────────────────────────────────
        services = sorted(candidates.values(), key=lambda c: c["path"])
        any_workspace = any("workspace" in s["sources"] for s in services)
        manifest_count = sum(1 for s in services if "manifest" in s["sources"])

        if any_workspace and services:
            confidence = "high"
        elif manifest_count >= 1:
            confidence = "high" if manifest_count == 1 or manifest_count >= 2 else "medium"
        elif any(s["has_dockerfile"] for s in services):
            confidence = "medium"
        else:
            confidence = "low"

        return json.dumps({
            "discovered_services": services,
            "monorepo_kind": monorepo_kind,
            "service_count": len(services),
            "discovery_confidence": confidence,
        }, indent=2)

    @tool
    async def extract_service_definitions() -> str:
        """
        Parse docker-compose.yml to extract all microservices and their configurations.
        This is critical for microservices architecture analysis.

        Returns: JSON with service names, ports, environments, volumes, and build contexts.
        """
        try:
            compose_content = await vcs.read_file(repo_url, "docker-compose.yml")
            if not compose_content:
                compose_content = await vcs.read_file(repo_url, "docker-compose.yaml")
        except Exception:
            return "docker-compose.yml not found"

        lines = compose_content.splitlines()
        services: dict[str, dict] = {}

        in_services = False
        services_indent = None
        current_service = None
        current_service_indent = None
        current_key = None
        current_key_indent = None

        for raw_line in lines:
            if not raw_line.strip() or raw_line.lstrip().startswith('#'):
                continue

            indent = len(raw_line) - len(raw_line.lstrip(' '))
            line = raw_line.strip()

            if line == "services:":
                in_services = True
                services_indent = indent
                current_service = None
                continue

            if in_services and services_indent is not None and indent <= services_indent:
                in_services = False
                current_service = None
                current_key = None

            if not in_services:
                continue

            if line.endswith(':') and not line.startswith('- '):
                key = line[:-1].strip()
                if current_service is None or indent == (services_indent + 2):
                    current_service = key
                    current_service_indent = indent
                    services[current_service] = {
                        "config": {
                            "image": "",
                            "build": "",
                            "ports": [],
                            "environment": [],
                            "volumes": [],
                            "depends_on": [],
                            "command": "",
                            "entrypoint": "",
                            "restart": "",
                        }
                    }
                    current_key = None
                    current_key_indent = None
                    continue

            if not current_service or current_service not in services:
                continue

            if ':' in line and not line.startswith('- '):
                key, value = line.split(':', 1)
                key = key.strip()
                value = value.strip().strip('"').strip("'")

                if key in ["image", "build", "command", "entrypoint", "restart"]:
                    services[current_service]["config"][key] = value
                    current_key = None
                    current_key_indent = None
                elif key in ["ports", "environment", "volumes", "depends_on"]:
                    current_key = key
                    current_key_indent = indent
                    if value and key == "depends_on":
                        services[current_service]["config"]["depends_on"].append(value)
                    elif value and key in ["ports", "environment", "volumes"]:
                        services[current_service]["config"][key].append(value)
                elif current_key == "depends_on" and indent > (current_key_indent or 0):
                    dep_name = key
                    if dep_name and dep_name not in services[current_service]["config"]["depends_on"]:
                        services[current_service]["config"]["depends_on"].append(dep_name)

            elif line.startswith('- ') and current_key and current_key_indent is not None and indent > current_key_indent:
                item = line[2:].strip().strip('"').strip("'")
                if current_key == "depends_on":
                    item = item.split(':', 1)[0].strip()
                    if item and item not in services[current_service]["config"]["depends_on"]:
                        services[current_service]["config"]["depends_on"].append(item)
                else:
                    services[current_service]["config"][current_key].append(item)

        edges = []
        for src, payload in services.items():
            for dst in payload.get("config", {}).get("depends_on", []):
                if dst in services:
                    edges.append({"service_from": src, "service_to": dst})

        # Resolve the true filesystem path for each service.
        # Priority: (1) explicit build: context in compose, (2) matched Dockerfile path,
        # (3) service name as a last-resort fallback.
        dockerfile_paths: list[str] = []
        try:
            dockerfile_files = await vcs.find_files(repo_url, "Dockerfile")
            dockerfile_paths = [f.path for f in dockerfile_files]
        except Exception:
            pass

        def _resolve_path(name: str, build: str) -> str:
            if build:
                return build
            if not dockerfile_paths:
                return name
            # Match the Dockerfile whose directory path contains this service
            # name as a path component (e.g. "src/accounting/Dockerfile" → "accounting").
            # Prefer shorter paths (the direct service directory over nested ones).
            name_lower = name.lower()
            candidates = []
            for df in sorted(dockerfile_paths, key=len):
                parts = df.replace("\\", "/").lower().split("/")
                dir_parts = parts[:-1]  # strip "Dockerfile"
                if name_lower in dir_parts:
                    candidates.append(os.path.dirname(df).replace("\\", "/"))
            if candidates:
                return candidates[0]
            return name

        service_paths: dict[str, str] = {}
        for name, payload in services.items():
            build = payload.get("config", {}).get("build", "")
            service_paths[name] = _resolve_path(name, build)

        # Emit dockerfile_paths so the LLM can read them directly without searching again
        dockerfile_map: dict[str, str] = {}
        for name, svc_path in service_paths.items():
            for df in dockerfile_paths:
                if df.startswith(svc_path + "/") or df == svc_path + "/Dockerfile":
                    dockerfile_map[name] = df
                    break

        return json.dumps(
            {
                "services": services,
                "service_count": len(services),
                "service_names": sorted(list(services.keys())),
                "service_paths": service_paths,
                "dockerfile_map": dockerfile_map,
                "depends_on_edges": edges,
            },
            indent=2,
        )

    @tool
    async def analyze_inter_service_communication() -> str:
        """
        Detect communication patterns between services: HTTP calls, gRPC, queues, events.
        Identifies which service calls which, protocol type, and data flow direction.
        """
        compose_content = await vcs.read_file(repo_url, "docker-compose.yml")
        if not compose_content:
            compose_content = await vcs.read_file(repo_url, "docker-compose.yaml")

        edges = []
        services: dict[str, list[str]] = {}
        current_service = None
        current_key = None
        in_services = False
        services_indent = None
        current_key_indent = None

        for raw_line in (compose_content or "").splitlines():
            if not raw_line.strip() or raw_line.lstrip().startswith('#'):
                continue
            indent = len(raw_line) - len(raw_line.lstrip(' '))
            line = raw_line.strip()

            if line == "services:":
                in_services = True
                services_indent = indent
                continue

            if in_services and services_indent is not None and indent <= services_indent:
                in_services = False
                current_service = None
                current_key = None

            if not in_services:
                continue

            if line.endswith(':') and not line.startswith('- ') and indent == services_indent + 2:
                current_service = line[:-1].strip()
                services[current_service] = []
                current_key = None
                current_key_indent = None
                continue

            if not current_service:
                continue

            if line.startswith("depends_on:"):
                current_key = "depends_on"
                current_key_indent = indent
                continue

            if current_key == "depends_on" and current_key_indent is not None and indent > current_key_indent:
                dep = ""
                if line.startswith('- '):
                    dep = line[2:].strip().split(':', 1)[0].strip()
                elif line.endswith(':'):
                    dep = line[:-1].strip()
                if dep and dep not in services[current_service]:
                    services[current_service].append(dep)

        def _service_role(name: str) -> str:
            lowered = name.lower()
            role_keywords = {
                "queue": ["kafka", "rabbit", "rmq", "sqs", "sns", "pubsub", "nats", "queue", "broker", "stream"],
                "cache": ["redis", "valkey", "memcache", "cache"],
                "database": ["postgres", "mysql", "maria", "mongo", "cassandra", "dynamo", "sqlite", "sql", "db"],
                "observability": ["otel", "collector", "jaeger", "grafana", "prometheus", "loki", "tempo"],
                "search": ["search", "opensearch", "elasticsearch"],
                "frontend": ["frontend", "web", "ui", "proxy", "gateway", "ingress", "edge"],
                "worker": ["worker", "consumer", "processor", "job", "cron", "scheduler", "batch"],
                "auth": ["auth", "identity", "sso", "oauth", "oidc", "login"],
                "api": ["api", "service", "backend", "server"],
            }
            for role, keywords in role_keywords.items():
                if any(keyword in lowered for keyword in keywords):
                    return role
            return "unknown"

        def _edge_profile(service_from: str, service_to: str) -> dict[str, Any]:
            src = service_from.lower()
            dst = service_to.lower()
            src_role = _service_role(service_from)
            dst_role = _service_role(service_to)

            if dst_role == "queue":
                if any(keyword in dst for keyword in ["rabbit", "rmq"]):
                    protocol = "amqp"
                elif any(keyword in dst for keyword in ["kafka"]):
                    protocol = "kafka"
                elif any(keyword in dst for keyword in ["nats"]):
                    protocol = "nats"
                elif any(keyword in dst for keyword in ["sqs", "sns", "pubsub"]):
                    protocol = "http"
                else:
                    protocol = "queue"
                return {
                    "protocol": protocol,
                    "communication_pattern": "async_queue",
                    "frequency_per_sec": 5.0 if src_role != "worker" else 20.0,
                    "data_size_kb": 5.0,
                    "is_critical": True,
                    "avg_latency_ms": 50.0,
                    "p99_latency_ms": 150.0,
                    "request_size_kb": 2.0,
                    "response_size_kb": 2.0,
                }

            if dst_role == "cache":
                protocol = "memcached" if "memcache" in dst else "redis"
                return {
                    "protocol": protocol,
                    "communication_pattern": "cache",
                    "frequency_per_sec": 10.0,
                    "data_size_kb": 2.0,
                    "is_critical": True,
                    "avg_latency_ms": 10.0,
                    "p99_latency_ms": 30.0,
                    "request_size_kb": 1.0,
                    "response_size_kb": 1.0,
                }

            if dst_role == "database":
                if any(keyword in dst for keyword in ["mongo"]):
                    protocol = "mongodb"
                elif any(keyword in dst for keyword in ["cassandra"]):
                    protocol = "cql"
                elif any(keyword in dst for keyword in ["dynamo"]):
                    protocol = "aws-api"
                else:
                    protocol = "sql"
                return {
                    "protocol": protocol,
                    "communication_pattern": "sync_db",
                    "frequency_per_sec": 8.0 if src_role != "worker" else 4.0,
                    "data_size_kb": 5.0,
                    "is_critical": True,
                    "avg_latency_ms": 30.0,
                    "p99_latency_ms": 120.0,
                    "request_size_kb": 2.0,
                    "response_size_kb": 2.0,
                }

            if dst_role == "observability":
                protocol = "grpc" if any(keyword in dst for keyword in ["collector", "jaeger", "tempo"]) else "http"
                pattern = "rpc" if protocol == "grpc" else "sync_http"
                return {
                    "protocol": protocol,
                    "communication_pattern": pattern,
                    "frequency_per_sec": 20.0,
                    "data_size_kb": 4.0,
                    "is_critical": True,
                    "avg_latency_ms": 20.0 if protocol == "grpc" else 35.0,
                    "p99_latency_ms": 60.0 if protocol == "grpc" else 100.0,
                    "request_size_kb": 1.0,
                    "response_size_kb": 2.0,
                }

            if dst_role == "search":
                return {
                    "protocol": "http",
                    "communication_pattern": "sync_query",
                    "frequency_per_sec": 3.0,
                    "data_size_kb": 5.0,
                    "is_critical": True,
                    "avg_latency_ms": 45.0,
                    "p99_latency_ms": 120.0,
                    "request_size_kb": 2.0,
                    "response_size_kb": 3.0,
                }

            if src_role in {"frontend", "api", "auth"} or dst_role in {"api", "auth"}:
                return {
                    "protocol": "http",
                    "communication_pattern": "sync_http",
                    "frequency_per_sec": 5.0,
                    "data_size_kb": 5.0,
                    "is_critical": True,
                    "avg_latency_ms": 40.0,
                    "p99_latency_ms": 120.0,
                    "request_size_kb": 2.0,
                    "response_size_kb": 3.0,
                }

            if src_role == "worker" or dst_role == "worker":
                return {
                    "protocol": "http",
                    "communication_pattern": "async_event" if "event" in dst or "topic" in dst else "sync_http",
                    "frequency_per_sec": 2.0,
                    "data_size_kb": 4.0,
                    "is_critical": False,
                    "avg_latency_ms": 60.0,
                    "p99_latency_ms": 180.0,
                    "request_size_kb": 2.0,
                    "response_size_kb": 2.0,
                }

            if any(keyword in dst for keyword in ["grpc", "rpc", "service"]):
                return {
                    "protocol": "grpc",
                    "communication_pattern": "rpc",
                    "frequency_per_sec": 4.0,
                    "data_size_kb": 4.0,
                    "is_critical": True,
                    "avg_latency_ms": 20.0,
                    "p99_latency_ms": 70.0,
                    "request_size_kb": 1.0,
                    "response_size_kb": 2.0,
                }

            return {
                "protocol": "http",
                "communication_pattern": "sync_http",
                "frequency_per_sec": 1.0,
                "data_size_kb": 5.0,
                "is_critical": False,
                "avg_latency_ms": 50.0,
                "p99_latency_ms": 150.0,
                "request_size_kb": 2.0,
                "response_size_kb": 2.0,
            }

        for service_from, deps in services.items():
            for service_to in deps:
                edge = _edge_profile(service_from, service_to)

                edges.append(
                    {
                        "service_from": service_from,
                        "service_to": service_to,
                        **edge,
                    }
                )

        return json.dumps({"services_edges": edges, "edge_count": len(edges)}, indent=2)

    @tool
    async def extract_external_services() -> str:
        """
        Identify external service dependencies: databases, caches, message queues, APIs.
        """
        compose_content = await vcs.read_file(repo_url, "docker-compose.yml")
        if not compose_content:
            compose_content = await vcs.read_file(repo_url, "docker-compose.yaml")

        service_names = []
        in_services = False
        services_indent = None
        for raw_line in (compose_content or "").splitlines():
            if not raw_line.strip() or raw_line.lstrip().startswith('#'):
                continue
            indent = len(raw_line) - len(raw_line.lstrip(' '))
            line = raw_line.strip()
            if line == "services:":
                in_services = True
                services_indent = indent
                continue
            if in_services and services_indent is not None and indent <= services_indent:
                in_services = False
            if in_services and indent == services_indent + 2 and line.endswith(':') and not line.startswith('- '):
                service_names.append(line[:-1].strip())

        external_services = []
        seen = set()

        rules = [
            ("database", ["postgres", "mysql", "mariadb", "mongodb", "mongo"]),
            ("cache", ["redis", "valkey", "memcache", "memcached"]),
            ("queue", ["kafka", "rabbit", "sqs", "pubsub"]),
            ("monitoring", ["prometheus", "grafana"]),
            ("tracing", ["jaeger", "zipkin"]),
            ("search", ["opensearch", "elasticsearch"]),
        ]

        for svc in service_names:
            low = svc.lower()
            for svc_type, tokens in rules:
                if any(token in low for token in tokens):
                    key = f"{svc_type}:{svc}"
                    if key not in seen:
                        external_services.append({"type": svc_type, "name": svc, "version": ""})
                        seen.add(key)
                    break

        return json.dumps({"external_services": external_services}, indent=2)

    @tool
    async def extract_dockerfile_details() -> str:
        """
        Parse Dockerfile to extract base image, exposed ports, entry point, and build artifacts.
        """
        try:
            dockerfile_content = await vcs.read_file(repo_url, "Dockerfile")
            if not dockerfile_content:
                return "Dockerfile not found"
        except:
            return "Dockerfile not found"

        details = {
            "base_image": None,
            "exposed_ports": [],
            "entry_point": None,
            "cmd": None,
            "volumes": [],
            "env_vars": {},
        }

        for line in dockerfile_content.split('\n'):
            line = line.strip()
            if not line or line.startswith('#'):
                continue

            if line.startswith('FROM '):
                details["base_image"] = line.replace('FROM', '').strip()
            elif line.startswith('EXPOSE '):
                port = line.replace('EXPOSE', '').strip()
                details["exposed_ports"].append(port)
            elif line.startswith('ENTRYPOINT '):
                details["entry_point"] = line.replace('ENTRYPOINT', '').strip()
            elif line.startswith('CMD '):
                details["cmd"] = line.replace('CMD', '').strip()
            elif line.startswith('VOLUME '):
                vol = line.replace('VOLUME', '').strip()
                details["volumes"].append(vol)
            elif line.startswith('ENV '):
                env_line = line.replace('ENV', '').strip()
                if '=' in env_line:
                    k, v = env_line.split('=', 1)
                    details["env_vars"][k] = v

        return json.dumps(details, indent=2)

    @tool
    async def extract_ci_cd_pipeline() -> str:
        """
        Parse CI/CD workflows to extract deployment patterns, build steps, and deployment targets.
        """
        ci_files = [
            ".github/workflows/ci.yml",
            ".github/workflows/deploy.yml",
            ".github/workflows/build.yml",
            ".gitlab-ci.yml",
            "Jenkinsfile",
            "azure-pipelines.yml",
        ]

        pipeline_info = {
            "platform": None,
            "deployment_targets": [],
            "image_registry": None,
            "files_found": []
        }

        for ci_file in ci_files:
            try:
                content = await vcs.read_file(repo_url, ci_file)
                if content:
                    pipeline_info["files_found"].append(ci_file)

                    if ".github" in ci_file:
                        pipeline_info["platform"] = "github_actions"
                    elif "gitlab" in ci_file:
                        pipeline_info["platform"] = "gitlab_ci"
                    elif "Jenkinsfile" in ci_file:
                        pipeline_info["platform"] = "jenkins"

                    if 'docker push' in content.lower():
                        pipeline_info["deployment_targets"].append("container_registry")
                    if 'kubectl' in content.lower():
                        pipeline_info["deployment_targets"].append("kubernetes")
                    if 'helm' in content.lower():
                        pipeline_info["deployment_targets"].append("helm")
            except Exception as e:
                logger.debug(f"CI/CD file not found: {ci_file}")

        return json.dumps(pipeline_info, indent=2)

    return [
        get_repo_overview,
        list_files,
        read_file,
        search_code,
        search_files,
        find_env_var_declarations,
        get_dependencies,
        analyze_concurrency_patterns,
        analyze_database_patterns,
        analyze_io_patterns,
        analyze_state_management,
        analyze_memory_cpu_characteristics,
        analyze_storage_requirements,
        extract_ast_facts,
        discover_services,
        extract_service_definitions,
        analyze_inter_service_communication,
        extract_external_services,
        extract_dockerfile_details,
        extract_ci_cd_pipeline,
    ]