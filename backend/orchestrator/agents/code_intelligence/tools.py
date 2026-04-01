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
        First tool to call. Returns repository name, description, topics, star
        count and whether it is a fork. Use this to orient before doing anything else.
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
    async def list_files(path: str = "", depth: int = 1) -> str:
        """
        List files under a path with limited depth.
        Use this to explore the repo structure before reading files.

        Args:
            path: subdirectory to list, empty string for repo root
            depth: how many directory levels deep to show (default 1)
        """
        files = await vcs.list_files(repo_url, path)

        def _depth(p: str) -> int:
            return p.count("/") - path.count("/") if path else p.count("/")

        filtered = [f.path for f in files if _depth(f.path) <= depth]
        if not filtered:
            return f"No files found under path: '{path}'"
        return "\n".join(filtered)

    @tool
    async def read_file(path: str) -> str:
        """
        Read a single file from the repository by its path relative to repo root.
        Use this to inspect Dockerfiles, CI configs, Procfiles, manifests, and
        entry point source files. Limit calls to files directly relevant to analysis.

        Args:
            path: relative path from repo root e.g. "app.py" or ".github/workflows/ci.yml"
        """
        content = await vcs.read_file(repo_url, path)
        if not content:
            return f"File not found: {path}"
        return content[:4000]

    @tool
    async def find_env_var_declarations(source_file: str) -> str:
        """
        Scan a single source file for environment variable references
        (os.getenv, process.env, os.Getenv, ENV[], std::env::var, System.getenv).
        Call this on the application's main entry point once you know what it is.

        Args:
            source_file: relative path to the file to scan e.g. "app.py"
        """
        content = await vcs.read_file(repo_url, source_file)
        if not content:
            return f"File not found: {source_file}"

        patterns = [
            r'os\.getenv\(["\']([A-Z][A-Z0-9_]+)["\']',
            r'os\.environ\[["\']([A-Z][A-Z0-9_]+)["\']',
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
    async def search_code(pattern: str) -> str:
        """
        Search for a regex pattern across the repository.
        Use this to find ports, frameworks (FastAPI, Flask, Express),
        and environment variable usage.

        Args:
            pattern: regex pattern e.g. "FastAPI|Flask" or "os\\.getenv"
        """
        results = await vcs.find_files(repo_url, pattern)
        if not results:
            return f"No matches found for pattern: {pattern}"
        return "\n".join(results[:50])

    return [
        get_repo_overview,
        list_files,
        read_file,
        search_code,
        find_env_var_declarations,
    ]