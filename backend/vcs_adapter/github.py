from __future__ import annotations
import logging
import os
import time
import uuid
import threading
import fnmatch
import json
import re
import httpx
import asyncio
from base64 import b64decode
from contextlib import asynccontextmanager

import websocket
from azure.identity import DefaultAzureCredential
from azure.mgmt.containerinstance import ContainerInstanceManagementClient
from azure.mgmt.containerinstance.models import (
    Container,
    ContainerGroup,
    ContainerGroupRestartPolicy,
    EnvironmentVariable,
    ImageRegistryCredential,
    OperatingSystemTypes,
    ResourceRequests,
    ResourceRequirements,
)
from azure.mgmt.resource import ResourceManagementClient
from backend.vcs_adapter.base import BaseVCSAdapter, RepoFile, RepoMeta, ExecResult
from backend.shared.config import settings

logger = logging.getLogger(__name__)
GITHUB_API_BASE = "https://api.github.com"

# ── Azure config ─────────────────────────────────────────────────────────────
AZURE_SUBSCRIPTION_ID = settings.AZURE_SUBSCRIPTION_ID
AZURE_RESOURCE_GROUP  = os.environ.get("AZURE_RESOURCE_GROUP", "nephelix-sandbox-rg")
AZURE_LOCATION        = os.environ.get("AZURE_LOCATION",       "austriaeast")
CLEANUP_RESOURCES     = os.environ.get("CLEANUP_RESOURCES", "true").lower() != "false"

SANDBOX_IMAGE = os.environ.get(
    "SANDBOX_IMAGE",
    "nephelixacr.azurecr.io/nephelix-sandbox:latest"
)
SANDBOX_ACR_SERVER   = os.environ.get("SANDBOX_ACR_SERVER",   "nephelixacr.azurecr.io")
SANDBOX_ACR_USERNAME = os.environ.get("SANDBOX_ACR_USERNAME", "nephelixacr")
SANDBOX_ACR_PASSWORD = os.environ.get("SANDBOX_ACR_PASSWORD", "")

SANDBOX_CPU_CORES = 0.5
SANDBOX_MEMORY_GB = 1.0

# Must be longer than the agent's asyncio.wait_for timeout (600s in agent.py).
SANDBOX_TIMEOUT_S = 1320 # 12 min — safely covers the 600s agent timeout


class GitHubAdapter(BaseVCSAdapter):

    def __init__(self, token: str = ""):
        self.token          = token
        self.credential     = DefaultAzureCredential()
        self.aci_client     = ContainerInstanceManagementClient(
            self.credential, AZURE_SUBSCRIPTION_ID
        )
        self.arm_client     = ResourceManagementClient(
            self.credential, AZURE_SUBSCRIPTION_ID
        )
        self.container_name:  str | None = None
        self.clone_succeeded: bool       = False

    # ── Infrastructure provisioning ───────────────────────────────────────────

    def ensure_resource_group(self) -> None:
        """
        Create the resource group if it does not already exist.
        Uses create_or_update which is atomic and idempotent.
        """
        logger.info(
            "[github_adapter] ensuring resource group %s exists in %s",
            AZURE_RESOURCE_GROUP, AZURE_LOCATION,
        )
        self.arm_client.resource_groups.create_or_update(
            AZURE_RESOURCE_GROUP,
            {"location": AZURE_LOCATION},
        )
        logger.info("[github_adapter] resource group ready")

    # ── Context manager — guaranteed destroy ──────────────────────────────────

    @asynccontextmanager
    async def sandbox(self, repo_url: str, token: str = ""):
        """
        Async context manager that:
          1. Creates the resource group if it doesn't exist
          2. Spins up the ACI container, installs syft, and clones the repo
          3. Yields self so callers can use exec() / grep_repo() / run_syft()
          4. Destroys the container (and optionally the resource group) in finally

        Usage:
            async with vcs.sandbox(repo_url) as vcs:
                sbom = vcs.run_syft()
        """
        try:
            self.ensure_resource_group()
            if not self.clone(repo_url, token):
                raise RuntimeError(f"Failed to clone repository {repo_url}")
            if not self.verify():
                raise RuntimeError("Sandbox verification failed after clone")
            yield self
        finally:
            try:
                logger.info("[github_adapter] starting sandbox cleanup")
                self.destroy()
                logger.info("[github_adapter] sandbox cleanup completed")
            except Exception as exc:
                logger.error(
                    "[github_adapter] cleanup error: %s", exc, exc_info=True
                )

    # ── HTTP helpers ──────────────────────────────────────────────────────────

    def headers(self) -> dict:
        h = {
            "Accept":               "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent":           "nephelix-app",
        }
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    def get_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
        headers=self.headers(),
        timeout=httpx.Timeout(
            connect=10,   # connection establishment
            read=60,      # reading response body — raise from 30
            write=10,
            pool=5,
        ),
        follow_redirects=True,
    )

    # ── Sandbox lifecycle ─────────────────────────────────────────────────────

    def clone(self, url: str, token: str = "") -> bool:
        self.container_name  = f"nephelix-clone-{uuid.uuid4().hex[:12]}"
        self.clone_succeeded = False

        logger.info(
            "[github_adapter] launching sandbox container %s for %s",
            self.container_name, self.mask_url(url),
        )

        auth_url = self.build_auth_url(url, token or self.token)
        clone_cmd = (
            f"cd / && "
            f"git clone --depth 1 {auth_url} /repo "
            f"&& echo 'CLONE_SUCCESS' || echo 'CLONE_FAILURE'; "
            f"sleep {SANDBOX_TIMEOUT_S}"
        )

        env_vars = []
        if token or self.token:
            env_vars.append(
                EnvironmentVariable(
                    name="GITHUB_TOKEN",
                    secure_value=token or self.token,
                )
            )

        container_group = ContainerGroup(
            location       = AZURE_LOCATION,
            os_type        = OperatingSystemTypes.LINUX,
            restart_policy = ContainerGroupRestartPolicy.NEVER,
            containers     = [
                Container(
                    name  = self.container_name,
                    image = SANDBOX_IMAGE,
                    resources = ResourceRequirements(
                        requests=ResourceRequests(
                            cpu          = SANDBOX_CPU_CORES,
                            memory_in_gb = SANDBOX_MEMORY_GB,
                        )
                    ),
                    command               = ["/bin/sh", "-c", clone_cmd],
                    environment_variables = env_vars or None,
                )
            ],
            image_registry_credentials = [
                ImageRegistryCredential(
                    server   = SANDBOX_ACR_SERVER,
                    username = SANDBOX_ACR_USERNAME,
                    password = SANDBOX_ACR_PASSWORD,
                )
            ] if SANDBOX_ACR_USERNAME else None,
        )

        try:
            poller = self.aci_client.container_groups.begin_create_or_update(
                resource_group_name  = AZURE_RESOURCE_GROUP,
                container_group_name = self.container_name,
                container_group      = container_group,
            )
            poller.result()
            logger.info("[github_adapter] container %s created", self.container_name)
            self.clone_succeeded = self._wait_for_clone()
            return self.clone_succeeded

        except Exception as exc:
            logger.error("[github_adapter] clone failed: %s", exc)
            return False

    def verify(self) -> bool:
        if not self.container_name:
            logger.error("[github_adapter] verify called before clone")
            return False
        if not self.clone_succeeded:
            logger.error("[github_adapter] clone failed (exit code != 0)")
            logger.error("Last logs:\n%s", self.get_logs()[-300:])
            return False
        logger.info("[github_adapter] clone verified successfully")
        return True

    def destroy(self) -> None:
        """Delete the container group. Optionally delete the resource group."""
        if not CLEANUP_RESOURCES:
            logger.info("[github_adapter] CLEANUP_RESOURCES disabled, skipping")
            return

        if self.container_name:
            try:
                self.aci_client.container_groups.begin_delete(
                    AZURE_RESOURCE_GROUP,
                    self.container_name,
                ).result()
                logger.info(
                    "[github_adapter] container group %s destroyed",
                    self.container_name,
                )
            except Exception as exc:
                logger.error(
                    "[github_adapter] failed to destroy container group %s: %s",
                    self.container_name, exc,
                )
            finally:
                self.container_name  = None
                self.clone_succeeded = False

        self._destroy_resource_group()

    def _destroy_resource_group(self) -> None:
        """Delete the entire resource group to clean up all sandbox resources."""
        if not CLEANUP_RESOURCES:
            return
        try:
            logger.info(
                "[github_adapter] destroying resource group %s", AZURE_RESOURCE_GROUP
            )
            self.arm_client.resource_groups.begin_delete(
                AZURE_RESOURCE_GROUP
            ).result()
            logger.info(
                "[github_adapter] resource group %s destroyed", AZURE_RESOURCE_GROUP
            )
        except Exception as exc:
            logger.error(
                "[github_adapter] failed to destroy resource group %s: %s",
                AZURE_RESOURCE_GROUP, exc,
            )

    def _wait_for_clone(self) -> bool:
        """Poll container logs until CLONE_SUCCESS / CLONE_FAILURE appears."""
        deadline = time.time() + SANDBOX_TIMEOUT_S
        while time.time() < deadline:
            try:
                logs = self.get_logs()
                if "CLONE_SUCCESS" in logs:
                    logger.info("[github_adapter] clone succeeded")
                    return True
                if "CLONE_FAILURE" in logs:
                    logger.error("[github_adapter] clone failed")
                    return False
            except Exception as exc:
                logger.warning("[github_adapter] polling error: %s", exc)
            time.sleep(5)
        logger.error("[github_adapter] clone timed out after %ds", SANDBOX_TIMEOUT_S)
        return False

    def get_logs(self) -> str:
        try:
            logs = self.aci_client.containers.list_logs(
                AZURE_RESOURCE_GROUP,
                self.container_name,
                self.container_name,
            )
            return logs.content or ""
        except Exception as exc:
            logger.warning("[github_adapter] could not retrieve logs: %s", exc)
            return ""

    # ── Exec inside the container ─────────────────────────────────────────────

    def exec(self, cmd: list[str], timeout: int = 30) -> ExecResult:
        """
        Execute a command in the running sandbox container via the ACI exec API.
        Must be called after a successful clone().
        """
        if not self.container_name:
            return ExecResult(stdout="", stderr="no active container", exit_code=1)
        if not self.clone_succeeded:
            return ExecResult(stdout="", stderr="clone did not succeed", exit_code=1)

        try:
            from azure.mgmt.containerinstance.models import (
                ContainerExecRequest,
                ContainerExecRequestTerminalSize,
            )

            exec_response = self.aci_client.containers.execute_command(
                resource_group_name    = AZURE_RESOURCE_GROUP,
                container_group_name   = self.container_name,
                container_name         = self.container_name,
                container_exec_request = ContainerExecRequest(
                    command       = " ".join(cmd),
                    terminal_size = ContainerExecRequestTerminalSize(rows=48, cols=256),
                ),
            )

            stdout = self.ws_collect(
                ws_uri   = exec_response.web_socket_uri,
                password = exec_response.password,
                timeout  = timeout,
            )
            return ExecResult(stdout=stdout, stderr="", exit_code=0)

        except Exception as exc:
            logger.error("[github_adapter] exec failed: %s", exc)
            return ExecResult(stdout="", stderr=str(exc), exit_code=1)

    # ── Grep (sync, runs inside container) ───────────────────────────────────

    def grep_repo(self, pattern: str) -> list[str]:
        """
        Sync grep over /repo using -rn -E.
        Returns 'filepath:line' strings with the /repo/ prefix stripped.
        Max 200 results. Call via run_in_executor from async code.
        This is the single source of truth for in-container grep —
        the async search_code() wrapper delegates here.
        """
        result = self.exec(
            [
                "grep", "-rn", "-E",
                "--include=*.py",   "--include=*.js",   "--include=*.ts",
                "--include=*.go",   "--include=*.rs",   "--include=*.java",
                "--include=*.php",  "--include=*.rb",   "--include=*.yml",
                "--include=*.yaml", "--include=*.toml", "--include=*.env",
                pattern, "/repo",
            ],
            timeout=30,
        )

        if result.exit_code != 0 and result.stderr:
            logger.warning("[github_adapter] grep error: %s", result.stderr)
            return []

        return [
            line.replace("/repo/", "", 1)
            for line in result.stdout.splitlines()
            if line.strip()
        ][:200]

    # ── Syft SBOM helpers ─────────────────────────────────────────────────────

    @staticmethod
    def _strip_ansi(text: str) -> str:
        """Remove ANSI terminal escape sequences from text."""
        # Covers CSI sequences (\x1b[...m/A/K/J etc.) and other ESC sequences
        ansi_re = re.compile(r'\x1b(?:\[[0-9;?]*[A-Za-z]|[^\[])') 
        return ansi_re.sub('', text)

    @staticmethod
    def _repair_truncated_json(json_str: str) -> str:
        """
        Attempt to repair a truncated JSON string by closing any open
        brackets/braces.  Also strips trailing commas that appear just before
        the synthetic closing tokens.
        """
        # Walk the string tracking open structures (ignoring chars inside strings)
        stack: list[str] = []
        in_string = False
        escape_next = False
        for ch in json_str:
            if escape_next:
                escape_next = False
                continue
            if ch == '\\' and in_string:
                escape_next = True
                continue
            if ch == '"':
                in_string = not in_string
                continue
            if in_string:
                continue
            if ch in ('{', '['):
                stack.append(ch)
            elif ch == '}':
                if stack and stack[-1] == '{':
                    stack.pop()
            elif ch == ']':
                if stack and stack[-1] == '[':
                    stack.pop()

        # Strip trailing comma so we can close cleanly
        tail = json_str.rstrip()
        if tail.endswith(','):
            tail = tail[:-1]

        # Close open structures in reverse order
        closers = {'[': ']', '{': '}'}
        for opener in reversed(stack):
            tail += closers[opener]
        return tail

    def run_syft(self) -> dict:
        """
        Run syft against the cloned /repo and return a parsed SBOM dict.

        Strategy (avoids ANSI pollution and WebSocket truncation):
          1. Run syft with --quiet and redirect JSON output to /tmp/syft_out.json
             inside the container.  --quiet suppresses the progress spinner so
             stdout stays clean.  Writing to a file sidesteps the WebSocket
             120-second read timeout that previously caused truncation.
          2. cat the file back via a second exec call.
          3. Strip any residual ANSI codes before JSON extraction.
          4. If the JSON is still malformed (e.g. partially written), attempt
             structural repair before falling back to manifest parsing.

        Returns {"packages": [{"name": "flask", "version": "3.1.0", "type": "python"}]}
        """
        import os

        # ── Step 1: Run syft quietly into a temp file ─────────────────────────
        # Use sh -c so we can chain commands and capture the exit code cleanly.
        # --quiet suppresses the ANSI spinner; -o json=... writes to a file.
        run_result = self.exec(
            [
                "/bin/sh", "-c",
                "syft /repo --quiet -o json=/tmp/syft_out.json && echo SYFT_OK || echo SYFT_FAIL",
            ],
            timeout=180,  # give syft plenty of time to finish
        )

        if "SYFT_FAIL" in run_result.stdout or run_result.exit_code != 0:
            logger.warning(
                "[github_adapter] syft command failed (exit %d): %s",
                run_result.exit_code, run_result.stderr or run_result.stdout,
            )
            return self._parse_manifest_files()

        # ── Step 2: Read the JSON file back from the container ─────────────────
        cat_result = self.exec(
            ["/bin/sh", "-c", "cat /tmp/syft_out.json"],
            timeout=60,
        )

        raw_stdout = cat_result.stdout or ""

        # Save raw output for debugging
        output_dir = os.path.expanduser("~/.claude/projects/c--Users-hedil-Downloads-Helexia/debug")
        os.makedirs(output_dir, exist_ok=True)
        output_file = os.path.join(output_dir, "syft_raw_output.json")
        if raw_stdout:
            try:
                with open(output_file, 'w', encoding='utf-8', errors='replace') as f:
                    f.write(raw_stdout)
                logger.info("[github_adapter] Saved syft raw output (%d chars) to %s",
                            len(raw_stdout), output_file)
            except OSError as exc:
                logger.warning("[github_adapter] Could not save debug file: %s", exc)

        if not raw_stdout.strip():
            logger.warning("[github_adapter] syft output file was empty, falling back to manifest parsing")
            return self._parse_manifest_files()

        # ── Step 3: Strip ANSI escape codes (defensive — shouldn't be present) ─
        stdout = self._strip_ansi(raw_stdout).strip()

        logger.debug("[github_adapter] syft output (first 500 chars): %s", stdout[:500])

        # ── Step 4: Locate the JSON object boundaries ──────────────────────────
        json_start = stdout.find('{')
        json_end   = stdout.rfind('}')

        if json_start == -1 or json_end == -1 or json_end < json_start:
            logger.warning(
                "[github_adapter] no valid JSON found in syft output, falling back to manifest parsing"
            )
            logger.debug("[github_adapter] full syft output: %s", stdout[:1000])
            return self._parse_manifest_files()

        json_str = stdout[json_start:json_end + 1]

        # ── Step 5: Parse — with progressive repair on failure ─────────────────
        sbom: dict | None = None

        # Attempt 1: raw parse (fast path)
        try:
            sbom = json.loads(json_str)
        except json.JSONDecodeError:
            pass

        if sbom is None:
            # Attempt 2: common fix-ups for malformed escape sequences
            # Step 2a: Fix invalid escape sequences (e.g., \@, \+, \:)
            json_fixed = re.sub(r'\\([^"\\/bfnrtu])', r'\1', json_str)
            # Step 2b: Remove control characters not valid in JSON
            json_fixed = re.sub(r'[\x00-\x1f]', '', json_fixed)
            # Step 2c: Remove trailing commas before ] or }
            json_fixed = re.sub(r',(\s*[}\]])', r'\1', json_fixed)
            # Step 2d: Remove leading commas in arrays
            json_fixed = re.sub(r'\[(\s*),', r'[\1', json_fixed)
            # Step 2e: Fix incomplete unicode escapes
            json_fixed = re.sub(r'\\u(?![0-9a-fA-F]{4})', '', json_fixed)
            # Step 2f: Remove remaining lone backslashes
            json_fixed = re.sub(r'\\(?!["\/bfnrtu])', '', json_fixed)

            try:
                sbom = json.loads(json_fixed)
            except json.JSONDecodeError:
                pass

        if sbom is None:
            # Attempt 3: the JSON may be truncated (WebSocket cut off mid-stream).
            # Repair by closing any open brackets/braces, then try again.
            logger.warning(
                "[github_adapter] syft JSON malformed — attempting truncation repair"
            )
            repaired = self._repair_truncated_json(json_fixed)
            try:
                sbom = json.loads(repaired)
                logger.info("[github_adapter] syft JSON recovered after truncation repair")
            except json.JSONDecodeError as e:
                logger.warning(
                    "[github_adapter] syft JSON still invalid after repair: %s at char %d",
                    e.msg, e.pos,
                )
                # Save for post-mortem
                try:
                    debug_file = os.path.join(output_dir, "syft_problematic_fixed.json")
                    with open(debug_file, 'w', encoding='utf-8', errors='replace') as f:
                        snippet = repaired[:e.pos + 500] if e.pos else repaired[:2000]
                        f.write(snippet)
                    logger.info("[github_adapter] Saved problematic JSON to %s", debug_file)
                except OSError:
                    pass
                logger.warning("[github_adapter] Syft JSON parsing failed completely, using manifest parsing instead")
                return self._parse_manifest_files()

        # Filter to only actual packages, exclude workflow files and other non-package artifacts
        package_types = {
            "npm", "gem", "python", "go-module", "cargo", "jar",
            "maven-jar", "apk", "deb", "rpm", "wheel", "egg",
            "java-archive", "php-composer", "rust-crate",
            "dotnet", "haskell", "perl", "r-package", "swift"
        }

        packages = []
        for artifact in sbom.get("artifacts", []):
            artifact_type = artifact.get("type", "")

            # Only include recognized package types (skip workflows, directories, etc.)
            if artifact_type in package_types:
                packages.append({
                    "name":    artifact.get("name", ""),
                    "version": artifact.get("version", ""),
                    "type":    artifact_type,
                })

        logger.info("[github_adapter] syft found %d packages", len(packages))
        return {"packages": packages}

    def _parse_manifest_files(self) -> dict:
        """
        Fallback: Parse manifest files directly when syft fails.
        Extracts dependencies from requirements.txt, package.json, etc.
        """
        packages = []

        # Check for Python dependencies
        try:
            reqs = self.exec(["cat", "/repo/requirements.txt"], timeout=10)
            if reqs.exit_code == 0 and reqs.stdout:
                for line in reqs.stdout.split('\n'):
                    line = line.strip()
                    if not line or line.startswith('#'):
                        continue
                    # Parse "package==version" format
                    if '==' in line:
                        name, version = line.split('==', 1)
                        packages.append({"name": name.strip(), "version": version.strip(), "type": "python-package"})
                    elif line:
                        packages.append({"name": line, "version": "", "type": "python-package"})
        except:
            pass

        # Check for Node dependencies
        try:
            pkg_json = self.exec(["cat", "/repo/package.json"], timeout=10)
            if pkg_json.exit_code == 0 and pkg_json.stdout:
                try:
                    pkg_data = json.loads(pkg_json.stdout)
                    for name, version in pkg_data.get("dependencies", {}).items():
                        packages.append({"name": name, "version": version, "type": "npm-package"})
                except:
                    pass
        except:
            pass

        logger.info("[github_adapter] manifest parsing found %d packages", len(packages))
        return {"packages": packages}

    # ── WebSocket output collector ────────────────────────────────────────────

    def ws_collect(self, ws_uri: str, password: str, timeout: int) -> str:
        """
        Connect to the ACI exec WebSocket, authenticate, collect all output.

        Protocol:
          1. Connect to ws_uri
          2. Send the password as the first message
          3. Read until the connection closes
        """
        chunks: list[str] = []
        done = threading.Event()

        def on_open(ws):
            ws.send(password)

        def on_message(ws, message):
            chunks.append(
                message.decode("utf-8", errors="replace")
                if isinstance(message, bytes)
                else message
            )

        def on_close(ws, close_status_code, close_msg):
            done.set()

        def on_error(ws, error):
            logger.warning("[github_adapter] websocket error: %s", error)
            done.set()

        app = websocket.WebSocketApp(
            ws_uri,
            on_open    = on_open,
            on_message = on_message,
            on_close   = on_close,
            on_error   = on_error,
        )

        thread = threading.Thread(
            target=app.run_forever,
            kwargs={"ping_interval": 0},
            daemon=True,
        )
        thread.start()

        if not done.wait(timeout=timeout):
            logger.warning(
                "[github_adapter] exec timed out after %ds, closing", timeout
            )
            app.close()

        thread.join(timeout=2)
        return "".join(chunks)

    # ── GitHub API methods ────────────────────────────────────────────────────

    async def get_repo_meta(self, repo_url: str) -> RepoMeta:
        owner, repo = self.parse_owner_repo(repo_url)
        async with self.get_client() as client:
            repo_r, lang_r, topic_r = await asyncio.gather(
                client.get(f"{GITHUB_API_BASE}/repos/{owner}/{repo}"),
                client.get(f"{GITHUB_API_BASE}/repos/{owner}/{repo}/languages"),
                client.get(
                    f"{GITHUB_API_BASE}/repos/{owner}/{repo}/topics",
                    headers={
                        **self.headers(),
                        "Accept": "application/vnd.github.mercy-preview+json",
                    },
                ),
            )
        repo_r.raise_for_status()
        data = repo_r.json()
        return RepoMeta(
            name           = data["name"],
            description    = data.get("description"),
            topics         = topic_r.json().get("names", []) if topic_r.is_success else [],
            default_branch = data.get("default_branch", "main"),
            languages      = lang_r.json() if lang_r.is_success else {},
            stars          = data.get("stargazers_count", 0),
            is_fork        = data.get("fork", False),
        )

    async def list_files(self, repo_url: str, path: str = "") -> list[RepoFile]:
        owner, repo = self.parse_owner_repo(repo_url)
        async with self.get_client() as client:
            r = await client.get(
                f"{GITHUB_API_BASE}/repos/{owner}/{repo}/git/trees/HEAD",
                params={"recursive": "1"},
            )
        r.raise_for_status()
        payload = r.json()
        if payload.get("truncated"):
            logger.warning("[github_adapter] tree truncated for %s", repo_url)
        return [
            RepoFile(path=item["path"])
            for item in payload.get("tree", [])
            if item["type"] == "blob"
            and (not path or item["path"].startswith(path))
        ]

    async def read_file(self, repo_url: str, path: str) -> str | None:
        owner, repo = self.parse_owner_repo(repo_url)
        async with self.get_client() as client:
            r = await client.get(
                f"{GITHUB_API_BASE}/repos/{owner}/{repo}/contents/{path}"
            )
        if r.status_code == 404:
            return None
        r.raise_for_status()
        data = r.json()
        if data.get("encoding") == "base64":
            return b64decode(data["content"]).decode("utf-8", errors="replace")
        return data.get("content")

    async def find_files(self, repo_url: str, pattern: str) -> list[RepoFile]:
        all_files = await self.list_files(repo_url)
        return [f for f in all_files if fnmatch.fnmatch(f.path, pattern)]

    async def search_code_api(self, repo_url: str, pattern: str) -> list[str]:
        """
        Search code via the GitHub Search API — works without a cloned sandbox.
        Rate-limited to 10 req/min unauthenticated, 30 req/min authenticated.
        Returns 'filepath: line' strings.
        """
        owner, repo = self.parse_owner_repo(repo_url)
        async with self.get_client() as client:
            r = await client.get(
                f"{GITHUB_API_BASE}/search/code",
                params={"q": f"{pattern} repo:{owner}/{repo}", "per_page": 30},
                headers={**self.headers(), "Accept": "application/vnd.github+json"},
            )
        if r.status_code == 422:
            # GitHub rejects regex — too complex or unsupported
            return []
        r.raise_for_status()
        items = r.json().get("items", [])
        return [item["path"] for item in items]  # API returns file paths, not line content

    # ── Utilities ─────────────────────────────────────────────────────────────

    def build_auth_url(self, url: str, token: str) -> str:
        url = url.strip()
        if url.startswith("git@github.com:"):
            url = "https://github.com/" + url[len("git@github.com:"):]
        if not url.endswith(".git"):
            url += ".git"
        if token:
            return url.replace("https://", f"https://{token}@")
        return url

    def mask_url(self, url: str) -> str:
        return url.split("@")[-1] if "@" in url else url

    @staticmethod
    def parse_owner_repo(repo_url: str) -> tuple[str, str]:
        m = re.search(r"github\.com[/:]([^/]+)/([^/\s]+?)(?:\.git)?$", repo_url)
        if not m:
            raise ValueError(f"Cannot parse GitHub URL: {repo_url}")
        return m.group(1), m.group(2)