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
        """
        First tool to call. Returns repository name, description, topics,
        language breakdown, default branch, and fork status.
        Use this to orient before doing anything else.
        """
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
 
        if not sbom or not sbom.get("packages"):
            return (
                "Syft found no packages. "
                "Fall back to read_file on manifest files (requirements.txt, "
                "pyproject.toml, package.json, go.mod, Cargo.toml, etc.)"
            )
 
        return json.dumps(sbom["packages"])
 
    return [
        get_repo_overview,
        list_files,
        read_file,
        search_code,
        search_files,
        find_env_var_declarations,
        get_dependencies
    ]