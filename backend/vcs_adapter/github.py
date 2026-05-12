from __future__ import annotations
import base64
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
            import shlex

            # For sh -c commands, wrap with double quotes (JSON will escape them)
            if len(cmd) >= 3 and cmd[0] in ("sh", "bash") and cmd[1] == "-c":
                # cmd is ["sh", "-c", "script"]
                script = cmd[2]
                # Wrap with double quotes - Azure's JSON encoding will handle escaping
                command_str = f'sh -c "{script}"'
            else:
                # For normal commands, quote each argument and join
                command_str = " ".join(shlex.quote(str(arg)) for arg in cmd)

            exec_response = self.aci_client.containers.execute_command(
                resource_group_name    = AZURE_RESOURCE_GROUP,
                container_group_name   = self.container_name,
                container_name         = self.container_name,
                container_exec_request = ContainerExecRequest(
                    command       = command_str,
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
        # BusyBox grep (used in the sandbox image) does not support --include or
        # --exclude-dir; omit those flags and filter results in Python instead.
        result = self.exec(
            ["grep", "-rn", "-E", pattern, "/repo"],
            timeout=30,
        )

        return [
            line.replace("/repo/", "", 1)
            for line in result.stdout.splitlines()
            if ":" in line                    # skip "Binary file X matches" messages
            and "/.git/" not in line
            and "/node_modules/" not in line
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

    # Package types we care about — used both in the in-container filter script
    # and in the fallback parser.
    _PKG_TYPES = frozenset({
        "npm", "gem", "python", "go-module", "cargo", "jar", "maven-jar",
        "apk", "deb", "rpm", "wheel", "egg", "java-archive", "php-composer",
        "rust-crate", "dotnet", "haskell", "perl", "r-package", "swift",
    })
    _PER_TYPE_CAP = 10  # 10 × ~10 types × ~75 bytes ≈ 7 KB — safely under PTY buffer

    def run_syft(self) -> dict:
        """
        Run syft against the cloned /repo and return a filtered package list.

        Strategy (avoids shell metacharacters entirely):
          1. Run syft with its native file-output flag → writes SBOM to /tmp.
             No shell piping needed; the multi-MB file stays in the container.
          2. Write a Python filter script to /tmp using a space-free python3 -c
             one-liner that decodes a base64 blob (base64 chars = A-Za-z0-9+/=,
             no spaces, no shell-special chars → safe as a single tokenised arg).
          3. Run the filter script: reads /tmp SBOM, prints slim JSON array to
             stdout.  Only ≤ _PER_TYPE_CAP × type-count entries cross the
             WebSocket — avoiding the truncation caused by multi-MB output.

        Returns {"packages": [{"name": "flask", "version": "3.1.0", "type": "python"}]}
        """
        from pathlib import Path as _Path

        # ── Step 1: run syft with native file output ──────────────────────────
        # Use syft's -o flag to write the SBOM directly to /tmp inside the
        # container.  This avoids the WebSocket size limit entirely; the full
        # JSON never crosses the wire.
        self.exec(
            ["syft", "/repo", "--quiet", "-o", "json=/tmp/syft_sbom.json"],
            timeout=300,
        )

        # ── Step 2: write the filter script ───────────────────────────────────
        # The filter script reads /tmp/syft_sbom.json, keeps at most _PER_TYPE_CAP
        # entries per allowed ecosystem type, and prints a slim JSON array.
        #
        # We base64-encode the script so it becomes a SINGLE TOKEN with no
        # spaces or shell-special characters.  The python3 -c argument is then
        # also space-free, so ACI exec tokenisation (space-split) delivers the
        # whole expression to python3 -c intact:
        #   cmd → ["python3", "-c", "open(...).write(b64decode(b'...'))"]
        _filter_lines = [
            "import json",
            f"types=set({json.dumps(sorted(self._PKG_TYPES))})",
            f"cap={self._PER_TYPE_CAP}",
            "d=json.load(open('/tmp/syft_sbom.json'))",
            "by_t={}",
            "seen=set()",
            "for a in d.get('artifacts',[]):",
            "    t=a.get('type','')",
            "    if t not in types: continue",
            "    k=(a.get('name',''),a.get('version',''))",
            "    if k in seen or len(by_t.get(t,[]))>=cap: continue",
            "    seen.add(k)",
            "    by_t.setdefault(t,[]).append({'name':k[0],'version':k[1],'type':t})",
            "out=[]",
            "[out.extend(v) for v in by_t.values()]",
            "print(json.dumps(out))",
        ]
        _script = "\n".join(_filter_lines)
        _b64    = base64.b64encode(_script.encode()).decode()  # single token, no spaces

        # The python3 -c expression itself has NO spaces:
        #   open('/tmp/syft_filter.py','wb').write(__import__('base64').b64decode(b'...'))
        # so ACI space-tokenisation delivers it to python3 as one argument.
        _write_expr = (
            f"open('/tmp/syft_filter.py','wb')"
            f".write(__import__('base64').b64decode(b'{_b64}'))"
        )
        self.exec(["python3", "-c", _write_expr], timeout=15)

        # ── Step 3: run the filter script ─────────────────────────────────────
        run_result = self.exec(["python3", "/tmp/syft_filter.py"], timeout=60)
        raw_stdout = run_result.stdout or ""

        # ── Save output for debugging ─────────────────────────────────────────
        try:
            _dbg_dir = _Path(__file__).resolve().parents[2] / "debug_output" / "syft"
            _dbg_dir.mkdir(parents=True, exist_ok=True)
            _dbg_file = _dbg_dir / f"syft_filtered_{int(time.time())}.txt"
            _dbg_file.write_text(raw_stdout, encoding="utf-8", errors="replace")
            logger.info(
                "[github_adapter] syft filter output saved → %s (%d chars)",
                _dbg_file, len(raw_stdout),
            )
        except Exception as _e:
            logger.warning("[github_adapter] could not save syft debug output: %s", _e)

        if not raw_stdout.strip():
            logger.warning("[github_adapter] syft filter returned empty output, falling back")
            return self._parse_manifest_files()

        # ── Strip PTY artifacts ───────────────────────────────────────────────
        stdout = self._strip_ansi(raw_stdout)
        stdout = re.sub(r'[\x00-\x1f\x7f]', '', stdout).strip()

        # ── Locate the JSON array ─────────────────────────────────────────────
        # The PTY echoes the command before output; skip to the first '[' which
        # is the JSON array printed by the filter script.
        # "python3 /tmp/syft_filter.py" contains no '[', so find() is unambiguous.
        json_start = stdout.find('[')
        json_end   = stdout.rfind(']')

        if json_start == -1 or json_end <= json_start:
            logger.warning(
                "[github_adapter] syft filter: no JSON array found, falling back. "
                "prefix: %r", raw_stdout[:300],
            )
            return self._parse_manifest_files()

        json_str = stdout[json_start:json_end + 1]

        packages: list[dict] | None = None
        try:
            packages = json.loads(json_str)
        except json.JSONDecodeError:
            repaired = self._repair_truncated_json(json_str)
            try:
                packages = json.loads(repaired)
            except json.JSONDecodeError:
                logger.warning(
                    "[github_adapter] syft filter output unparseable after repair, "
                    "falling back. prefix: %r", json_str[:300],
                )
                return self._parse_manifest_files()

        if not isinstance(packages, list):
            return self._parse_manifest_files()

        by_type: dict[str, int] = {}
        for p in packages:
            by_type[p.get("type", "?")] = by_type.get(p.get("type", "?"), 0) + 1

        logger.info(
            "[github_adapter] syft found %d packages (%d types): %s",
            len(packages), len(by_type),
            ", ".join(f"{t}={n}" for t, n in sorted(by_type.items())),
        )
        return {"packages": packages}

    def _parse_manifest_files(self) -> dict:
        """
        Fallback: Parse manifest files directly when syft fails.
        Extracts dependencies from requirements.txt, package.json, etc.
        """
        packages = []

        # Lines that look like shell error messages — never valid dependency names
        _ERROR_PREFIXES = (
            "cat:", "command terminated", "error:", "failed:", "no such file",
            "permission denied", "sh:", "bash:",
        )

        def _looks_like_error(line: str) -> bool:
            ll = line.lower()
            return any(ll.startswith(p) for p in _ERROR_PREFIXES)

        # Check for Python dependencies (root-level requirements.txt only)
        try:
            reqs = self.exec(["cat", "/repo/requirements.txt"], timeout=10)
            stdout = reqs.stdout or ""
            # ACI exec doesn't reliably return exit_code; guard by checking content
            if stdout and not _looks_like_error(stdout.strip().splitlines()[0] if stdout.strip() else ""):
                for line in stdout.split('\n'):
                    line = line.strip()
                    if not line or line.startswith('#') or _looks_like_error(line):
                        continue
                    if '==' in line:
                        name, version = line.split('==', 1)
                        packages.append({"name": name.strip(), "version": version.strip(), "type": "python"})
                    else:
                        # Only accept lines that look like valid package names
                        pkg = line.split(';')[0].split('[')[0].strip()
                        if pkg and re.match(r'^[A-Za-z0-9._-]+$', pkg):
                            packages.append({"name": pkg, "version": "", "type": "python"})
        except Exception:
            pass

        # Check for Node dependencies (root-level package.json only)
        try:
            pkg_json = self.exec(["cat", "/repo/package.json"], timeout=10)
            stdout = pkg_json.stdout or ""
            if stdout and not _looks_like_error(stdout.strip().splitlines()[0] if stdout.strip() else ""):
                try:
                    pkg_data = json.loads(stdout)
                    for name, version in pkg_data.get("dependencies", {}).items():
                        packages.append({"name": name, "version": version, "type": "npm"})
                except Exception:
                    pass
        except Exception:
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
          3. Read until the connection closes or timeout
        """
        chunks: list[str] = []
        done = threading.Event()

        def on_open(ws):
            ws.send(password)

        def on_message(ws, message):
            data = (
                message.decode("utf-8", errors="replace")
                if isinstance(message, bytes)
                else message
            )
            chunks.append(data)
            logger.debug("[github_adapter] ws message received: %d bytes", len(data))

        def on_close(ws, close_status_code, close_msg):
            logger.debug("[github_adapter] ws closed with code %s", close_status_code)
            done.set()

        def on_error(ws, error):
            # websocket-client dispatches incoming close frames as errors;
            # opcode=8 is a normal close — on_close will set done.
            if "opcode=8" in str(error):
                return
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
        output = "".join(chunks)
        logger.debug("[github_adapter] ws_collect returning %d bytes", len(output))
        return output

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
        # A bare filename pattern (no "/" or "**") must match anywhere in the tree,
        # not just at the root.  fnmatch("src/foo/Dockerfile", "Dockerfile") is False,
        # so fall back to basename matching when the pattern has no path component.
        if "/" not in pattern and "**" not in pattern:
            return [f for f in all_files if fnmatch.fnmatch(os.path.basename(f.path), pattern)]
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