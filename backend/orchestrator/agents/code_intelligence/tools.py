import re
import json
import asyncio
import logging
from langchain_core.tools import tool
from backend.vcs_adapter.base import BaseVCSAdapter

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
        if not content:
            return f"File not found: {path}"
        return content[:4000]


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

        if len(packages) > 100:
            logger.info(f"[get_dependencies] Truncating {len(packages)} packages to 100 to prevent output truncation")
            packages = packages[:100]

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
    async def extract_service_definitions() -> str:
        """
        Parse docker-compose.yml to extract all microservices and their configurations.
        This is critical for microservices architecture analysis.

        Returns: JSON with service names, ports, environments, volumes, and build contexts.
        """
        if not getattr(vcs, "clone_succeeded", False):
            return "Service extraction unavailable: repository not cloned"

        try:
            compose_content = await vcs.read_file(repo_url, "docker-compose.yml")
            if not compose_content:
                compose_content = await vcs.read_file(repo_url, "docker-compose.yaml")
        except:
            return "docker-compose.yml not found"

        # Simple YAML parsing without external deps
        services = {}
        current_service = None

        for line in compose_content.split('\n'):
            line_stripped = line.strip()
            if ':' not in line_stripped:
                continue

            key, value = line_stripped.split(':', 1)
            key = key.strip()
            value = value.strip()

            # Detect service definitions (no leading spaces means top-level key)
            if value == '' and not line.startswith(' '):
                current_service = key
                services[current_service] = {"config": {}}
            elif current_service and key in ['image', 'build', 'ports', 'environment', 'env_file', 'volumes', 'depends_on', 'command', 'entrypoint']:
                if key not in services[current_service]["config"]:
                    services[current_service]["config"][key] = []
                services[current_service]["config"][key].append(value)

        return json.dumps({"services": services}, indent=2)

    @tool
    async def analyze_inter_service_communication() -> str:
        """
        Detect communication patterns between services: HTTP calls, gRPC, queues, events.
        Identifies which service calls which, protocol type, and data flow direction.
        """
        if not getattr(vcs, "clone_succeeded", False):
            return "Communication analysis unavailable"

        patterns = {
            "http_service_calls": r"http://[a-zA-Z0-9\-_]+:|http://localhost:|requests\.(get|post|put|delete)",
            "grpc_calls": r"grpc\.|\.stub\(|Channel\(",
            "kafka": r"KafkaProducer|KafkaConsumer|topic\.publish",
            "rabbitmq": r"pika\.|amqp:|basic_publish",
            "aws_sqs": r"send_message|receive_message",
            "gcp_pubsub": r"publisher\.publish",
            "redis": r"redis\.Redis|redis_client",
            "database": r"conn\.|cursor\(|query\(|execute\(",
        }

        findings = {}
        loop = asyncio.get_event_loop()
        for comm_type, regex in patterns.items():
            results = await loop.run_in_executor(None, vcs.grep_repo, regex)
            if results:
                findings[comm_type] = {"count": len(results), "files_sample": results[:3]}

        return json.dumps(findings, indent=2)

    @tool
    async def extract_external_services() -> str:
        """
        Identify external service dependencies: databases, caches, message queues, APIs.
        """
        external_services = {
            "databases": [],
            "caches": [],
            "queues": [],
            "monitoring": [],
            "tracing": [],
        }

        try:
            compose_content = await vcs.read_file(repo_url, "docker-compose.yml")
            if not compose_content:
                compose_content = await vcs.read_file(repo_url, "docker-compose.yaml")

            for line in compose_content.split('\n'):
                line_lower = line.lower()

                if 'postgres' in line_lower:
                    external_services["databases"].append({"type": "postgres", "source": "docker-compose"})
                elif 'mysql' in line_lower:
                    external_services["databases"].append({"type": "mysql", "source": "docker-compose"})
                elif 'mongodb' in line_lower:
                    external_services["databases"].append({"type": "mongodb", "source": "docker-compose"})
                elif 'redis' in line_lower:
                    external_services["caches"].append({"type": "redis", "source": "docker-compose"})
                elif 'rabbit' in line_lower:
                    external_services["queues"].append({"type": "rabbitmq", "source": "docker-compose"})
                elif 'kafka' in line_lower:
                    external_services["queues"].append({"type": "kafka", "source": "docker-compose"})
                elif 'prometheus' in line_lower:
                    external_services["monitoring"].append({"type": "prometheus", "source": "docker-compose"})
                elif 'jaeger' in line_lower:
                    external_services["tracing"].append({"type": "jaeger", "source": "docker-compose"})
        except:
            pass

        return json.dumps(external_services, indent=2)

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
        extract_service_definitions,
        analyze_inter_service_communication,
        extract_external_services,
        extract_dockerfile_details,
        extract_ci_cd_pipeline,
    ]