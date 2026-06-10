from __future__ import annotations
import base64
import logging
import os
import ssl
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

try:
    import certifi
except ImportError:                       # pragma: no cover
    certifi = None


def _exec_ws_insecure() -> bool:
    """True when exec-websocket TLS verification is explicitly disabled.

    Opt-in via the `EXEC_WS_INSECURE` env var or .env key — for machines
    behind an HTTPS-inspecting AV/proxy whose re-signing root the OS does
    not trust, where verification simply cannot succeed.
    """
    raw = os.environ.get("EXEC_WS_INSECURE")
    if raw is None:
        try:
            from backend.shared.config import settings as _s
            raw = getattr(_s, "EXEC_WS_INSECURE", None)
        except Exception:               # pragma: no cover
            raw = None
    return str(raw or "").strip().lower() in ("1", "true", "yes", "on")


def _ws_sslopt() -> dict:
    """SSL options for the ACI exec websocket.

    The ACI exec endpoint can serve an INCOMPLETE certificate chain (it
    omits an intermediate CA). Windows' native TLS stack fetches the
    missing intermediate automatically ("AIA chasing"); Python's OpenSSL
    does not — so even a context loaded with certifi + the OS root store
    fails with "unable to get local issuer certificate".

    `truststore` delegates verification to the OS-native verifier, which
    handles AIA — prefer it when installed. Otherwise fall back to an
    OS-store + certifi context (fine whenever the served chain is
    complete).
    """
    _log = logging.getLogger(__name__)

    # Escape hatch: HTTPS-inspecting AV/proxy whose re-signing root is not
    # in the trust store — verification can't succeed, so allow it off.
    if _exec_ws_insecure():
        _log.warning("[github_adapter] exec websocket SSL context: "
                     "VERIFICATION DISABLED (EXEC_WS_INSECURE) — the "
                     "connection is encrypted but NOT authenticated; "
                     "use only on a trusted network")
        return {"cert_reqs": ssl.CERT_NONE, "check_hostname": False}

    # Preferred: OS-native verification (handles incomplete chains / AIA).
    try:
        import truststore
        ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        _log.info("[github_adapter] exec websocket SSL context: truststore "
                  "(OS-native verification)")
        return {"context": ctx}
    except ImportError:
        _log.warning("[github_adapter] truststore not installed — falling back "
                     "to a certifi context (run: pip install truststore)")
    except Exception as exc:                # pragma: no cover
        _log.warning("[github_adapter] truststore unavailable (%r) — falling "
                     "back to a certifi context", exc)

    # Fallback: OS root store + certifi bundle.
    ctx = ssl.create_default_context()
    src = "OS trust store only"
    if certifi is not None:
        try:
            ctx.load_verify_locations(certifi.where())
            src = f"OS store + certifi ({certifi.where()})"
        except Exception:                 # pragma: no cover
            pass
    _log.info("[github_adapter] exec websocket SSL context: %s", src)
    return {"context": ctx}


def _apply_fix(content: str, before: str, after: str) -> tuple[str, bool, str]:
    """Apply one proposed fix to a file's `content` by replacing the `before`
    snippet with `after`.

    Returns (new_content, applied, skip_reason). A fix whose `before` snippet
    no longer matches the file is reported, never silently dropped.
    """
    before = before or ""
    after = after or ""
    if not before.strip():
        return content, False, "empty 'before' snippet"
    if before == after:
        return content, False, "no-op (before == after)"
    if before not in content:
        return content, False, "snippet not found in file (source may have drifted)"
    return content.replace(before, after, 1), True, ""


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

    def _syft_sbom_packages(self) -> list[dict]:
        """Run syft → slim resolved-package list (or [] on any failure).

        syft only catalogs *resolved* deps (lockfiles / installed
        artifacts).  Returns [] — NOT the manifest fallback — on any
        failure; `run_syft` orchestrates the union + fallback so this
        stays a single-responsibility helper.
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

        # ── Step 2: run the pre-baked filter script ───────────────────────────
        # syft_filter.py is baked into the image at /opt/helex/scripts/.
        # We pass {types, cap} as a URL-safe-b64 argv token (no shell-hostile
        # chars) and read a gzip+b64 framed result — identical transport to
        # scip_index / edge_finder / svc_parse.  The old approach inline-wrote
        # the filter via `python3 -c "open(...).write(b64decode(b'<STD-B64>'))"`
        # whose `+` chars were URL-decoded to spaces by ACI's argv→sh -c,
        # corrupting the script and forcing the manifest fallback on most runs.
        _cfg = {"types": sorted(self._PKG_TYPES), "cap": self._PER_TYPE_CAP}
        _cfg_b64 = base64.urlsafe_b64encode(json.dumps(_cfg).encode()).decode()
        run_result = self.exec(
            ["python3", "/opt/helex/scripts/syft_filter.py", _cfg_b64],
            timeout=60,
        )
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
            return []

        # ── Decode the ||GZ:...|| framed payload ──────────────────────────────
        cleaned = self._strip_ansi(raw_stdout)
        m = re.search(r"\|\|GZ:(.*?)\|\|", cleaned, re.DOTALL)
        is_gz = bool(m)
        if not m:
            m = re.search(r"\|\|(.*?)\|\|", cleaned, re.DOTALL)
        if not m:
            logger.warning(
                "[github_adapter] syft filter: no framed payload, falling back. "
                "prefix: %r", raw_stdout[:300],
            )
            return []

        b64body = re.sub(r"[^A-Za-z0-9+/]", "", m.group(1))
        b64body += "=" * ((4 - len(b64body) % 4) % 4)
        try:
            decoded = base64.b64decode(b64body)
            if is_gz:
                import gzip as _gz
                decoded = _gz.decompress(decoded)
            doc = json.loads(decoded.decode("utf-8", errors="replace"))
        except Exception as exc:
            logger.warning(
                "[github_adapter] syft filter decode failed: %r, falling back", exc,
            )
            return []

        if isinstance(doc, dict) and doc.get("fatal_error"):
            logger.warning(
                "[github_adapter] syft_filter crashed:\n%s",
                doc["fatal_error"][:1500],
            )
            return []

        packages = doc.get("packages") if isinstance(doc, dict) else None
        if not isinstance(packages, list):
            return []

        by_type: dict[str, int] = {}
        for p in packages:
            by_type[p.get("type", "?")] = by_type.get(p.get("type", "?"), 0) + 1
        logger.info(
            "[github_adapter] syft resolved %d packages (%d types): %s",
            len(packages), len(by_type),
            ", ".join(f"{t}={n}" for t, n in sorted(by_type.items())),
        )
        return packages

    def _collect_lockfile_deps(self) -> list[dict]:
        """Run the pre-baked dep_collect.py → polyglot lockfile/manifest
        package list (or [] on failure).

        Complements syft: parses EVERY dependency file under /repo
        (package-lock.json, yarn.lock, pnpm-lock.yaml, bun.lock,
        package.json, poetry.lock, uv.lock, Pipfile.lock, requirements*,
        pyproject.toml, go.mod, Cargo.lock, Gemfile.lock, composer.lock,
        pom.xml) so ecosystems syft couldn't resolve still surface.
        """
        run_result = self.exec(
            ["python3", "/opt/helex/scripts/dep_collect.py"],
            timeout=90,
        )
        raw = run_result.stdout or ""
        cleaned = self._strip_ansi(raw)

        # A crashed script emits a PARTIAL main frame followed by the
        # crash-recovery frame, so a single non-greedy `||GZ:(.*?)||`
        # match grabs the truncated first one (its "terminator" is the
        # `||` of the next frame's `||GZ:` prefix) → EOFError on
        # gunzip, and the real traceback in the recovery frame is never
        # seen.  Decode EVERY `||GZ:` / `||` frame, keep the last that
        # yields valid JSON.
        import gzip as _gz
        starts = [mm.start() for mm in re.finditer(r"\|\|(?:GZ:)?", cleaned)]
        doc = None
        for i, s in enumerate(starts):
            seg = cleaned[s:(starts[i + 1] if i + 1 < len(starts) else len(cleaned))]
            gz = seg.startswith("||GZ:")
            body = seg[5:] if gz else seg[2:]
            body = re.sub(r"[^A-Za-z0-9+/]", "", body)
            if not body:
                continue
            body += "=" * ((4 - len(body) % 4) % 4)
            try:
                dec = base64.b64decode(body)
                if gz:
                    dec = _gz.decompress(dec)
                cand = json.loads(dec.decode("utf-8", errors="replace"))
                if isinstance(cand, dict):
                    doc = cand  # last valid wins
            except Exception:
                continue
        if doc is None:
            logger.warning(
                "[github_adapter] dep_collect: no decodable frame, prefix=%r",
                raw[:200],
            )
            return []
        if doc.get("fatal_error"):
            logger.warning(
                "[github_adapter] dep_collect crashed:\n%s",
                str(doc["fatal_error"])[:1500],
            )
            return []
        pkgs = doc.get("packages")
        return pkgs if isinstance(pkgs, list) else []

    def run_syft(self) -> dict:
        """Polyglot dependency list = syft (resolved) ∪ lockfile/manifest
        collector, deduped by (name, type) preferring resolved versions.

        Either source alone is incomplete:
          * syft skips ecosystems with no committed lockfile (a frontend
            shipping only package.json → 0 npm packages from syft)
          * the lockfile collector has no installed-artifact visibility
        The union makes `dependencies` polyglot-complete, which the IaC
        synthesizer needs to build each service's image correctly.

        Returns {"packages": [{"name","version","type","source"}, ...]}
        """
        syft_pkgs = self._syft_sbom_packages()
        lock_pkgs = self._collect_lockfile_deps()

        if not syft_pkgs and not lock_pkgs:
            logger.warning(
                "[github_adapter] syft + dep_collect both empty, "
                "falling back to manifest read"
            )
            return self._parse_manifest_files()

        # Union by (normalized-name, type).  Prefer: has-version over not;
        # syft (installed/resolved) over lockfile over bare manifest.
        def _src_rank(pkg: dict) -> int:
            src = (pkg.get("source") or "")
            if pkg.get("_syft"):
                return 3
            if "lock" in src or "shrinkwrap" in src:
                return 2
            if src:
                return 1
            return 0

        for p in syft_pkgs:
            p["_syft"] = True

        merged: dict[tuple, dict] = {}
        for p in (syft_pkgs + lock_pkgs):
            name = (p.get("name") or "").strip()
            typ = p.get("type") or "?"
            if not name:
                continue
            key = (name.lower(), typ)
            cur = merged.get(key)
            if cur is None:
                merged[key] = p
                continue
            # Keep the better entry
            cur_has_v = bool(cur.get("version"))
            new_has_v = bool(p.get("version"))
            if (new_has_v and not cur_has_v) or (
                new_has_v == cur_has_v and _src_rank(p) > _src_rank(cur)
            ):
                merged[key] = p

        # Per-type cap (now generous — gzip transport removed the old
        # PTY-buffer constraint that forced cap=10).
        cap = max(self._PER_TYPE_CAP, 300)
        by_type_list: dict[str, list] = {}
        for p in merged.values():
            p.pop("_syft", None)
            by_type_list.setdefault(p.get("type", "?"), []).append(p)
        packages: list[dict] = []
        for lst in by_type_list.values():
            packages.extend(lst[:cap])

        _counts = {t: len(v) for t, v in by_type_list.items()}
        logger.info(
            "[github_adapter] deps unioned: %d total (syft=%d lock=%d) types=%s",
            len(packages), len(syft_pkgs), len(lock_pkgs),
            ", ".join(f"{t}={n}" for t, n in sorted(_counts.items())),
        )
        return {"packages": packages}

    # ── Chunked sandbox file write ────────────────────────────────────────────
    _SANDBOX_HELPER_INSTALLED = False
    _SANDBOX_HELPER_PATH = "/opt/helex/scripts/_helex_helper.py"

    def _install_sandbox_helper(self) -> bool:
        """Verify the sandbox file-ops helper is available.

        The helper is baked into the sandbox image at
        /opt/helex/scripts/_helex_helper.py (source: sandbox_scripts/
        _helex_helper.py) — nothing is installed at runtime.

        The old approach wrote the helper at runtime via
        `python3 -c "open(...).write(b64decode(b'...'))"`. ACI's
        argv→shell handling mangled the embedded quotes and the
        standard-base64 `+`/`/` chars, so the file was never created and
        every sandbox file read/write failed. Baking it into the image is
        the same fix already used for svc_parse / syft_filter / trivy_scan.

        Subcommands: see sandbox_scripts/_helex_helper.py.
        """
        if self._SANDBOX_HELPER_INSTALLED:
            return True

        # Smoke-test: `size` on a known path proves the baked helper runs.
        r = self.exec(
            ["python3", self._SANDBOX_HELPER_PATH, "size", "/etc/hostname"],
            timeout=15,
        )
        if re.search(r"\|\|SZ=(-?\d+)\|\|", self._strip_ansi(r.stdout or "")):
            self._SANDBOX_HELPER_INSTALLED = True
            return True

        logger.warning(
            "[github_adapter] sandbox helper smoke-test failed — the helper "
            "is missing from the image (rebuild Dockerfile.sandbox); "
            "stdout prefix: %r",
            (r.stdout or "")[:300],
        )
        return False

    def _sandbox_file_size(self, path: str) -> int:
        """Return the size of `path` inside the sandbox, or -1 on parse failure,
        -2 if the file doesn't exist.  Requires _install_sandbox_helper first."""
        r = self.exec(
            ["python3", self._SANDBOX_HELPER_PATH, "size", path],
            timeout=15,
        )
        cleaned = self._strip_ansi(r.stdout or "")
        m = re.search(r"\|\|SZ=(-?\d+)\|\|", cleaned)
        if not m:
            logger.warning(
                "[github_adapter] _sandbox_file_size: no marker in stdout. raw=%r",
                (r.stdout or "")[:300],
            )
            return -1
        return int(m.group(1))

    def _read_sandbox_file(self, path: str, chunk_size: int = 1500) -> "bytes | None":
        """Read a file from the sandbox in fixed-size chunks via the helper.

        Each chunk is base64-encoded with a length prefix and framed with
        `||READ=N:<b64>||`.  Small (~2 KB) output per call means PTY can't
        silently shift bytes mid-stream (the failure mode that broke our
        large stdout payloads — a stray byte injected at offset ~16 KB
        caused everything after to be bit-shifted).

        Returns the file bytes on success, None on any chunk failure.
        """
        if not self._install_sandbox_helper():
            logger.error("[github_adapter] _read_sandbox_file: helper install failed")
            return None

        total = self._sandbox_file_size(path)
        if total < 0:
            return None
        if total == 0:
            return b""

        buf = bytearray()
        offset = 0
        # Safety cap — should never trigger unless `total` is bogus
        max_iterations = (total // chunk_size) + 10
        i = 0
        while offset < total and i < max_iterations:
            i += 1
            r = self.exec(
                ["python3", self._SANDBOX_HELPER_PATH, "read",
                 path, str(offset), str(chunk_size)],
                timeout=30,
            )
            cleaned = self._strip_ansi(r.stdout or "")
            # Accept any non-`|` chars for the b64 payload — `=` padding chars
            # appear when the chunk length isn't a multiple of 3, and our
            # earlier `[A-Za-z0-9_\-]+` class wrongly excluded them.
            m = re.search(r"\|\|READ=(\d+):([^|]*)\|\|", cleaned)
            if not m:
                err = re.search(r"\|\|READ_ERR=(.+?)\|\|", cleaned)
                logger.error(
                    "[github_adapter] _read_sandbox_file: chunk at offset=%d "
                    "failed; err=%s stdout=%r",
                    offset,
                    err.group(1) if err else "?",
                    cleaned[:200],
                )
                return None
            n = int(m.group(1))
            # Strip any whitespace PTY may have injected, then re-pad
            chunk_b64 = re.sub(r"\s+", "", m.group(2))
            if len(chunk_b64) % 4:
                chunk_b64 += "=" * ((4 - len(chunk_b64) % 4) % 4)
            try:
                chunk = base64.urlsafe_b64decode(chunk_b64)
            except Exception as e:
                logger.error(
                    "[github_adapter] _read_sandbox_file: b64 decode failed "
                    "at offset=%d: %r",
                    offset, e,
                )
                return None
            if len(chunk) != n:
                logger.warning(
                    "[github_adapter] _read_sandbox_file: chunk size "
                    "mismatch offset=%d declared=%d decoded=%d",
                    offset, n, len(chunk),
                )
            buf.extend(chunk)
            offset += len(chunk)
            if len(chunk) == 0:
                # EOF marker; stop loop
                break

        if len(buf) != total:
            logger.warning(
                "[github_adapter] _read_sandbox_file: final size mismatch "
                "path=%s expected=%d got=%d",
                path, total, len(buf),
            )
        return bytes(buf)

    def _write_sandbox_file(self, content: bytes, dest: str,
                            chunk_size: int = 3500,
                            max_chunk_retries: int = 3) -> bool:
        """Write content into the sandbox at `dest` via helper-script append.

        Design notes:
          * All file ops go through the pre-installed helper at
            `/tmp/_helex_helper.py`.  Argv tokens only — no shell quoting of
            Python source, no `-c` expressions with embedded quotes.
          * Each `append` returns `||APP=N||` (N = total size after append),
            so success is confirmed in the same round-trip.
          * **Empirical limit: total command length must stay below ~2064
            chars.**  Above that, Azure ACI's exec transport injects
            whitespace into the command string at the boundary, splitting
            our b64 chunk into two argv tokens and corrupting the decode
            (observed: argv_diag=4 instead of 3, B64_LEN=2007 instead of
            3500, `binascii.Error('Incorrect padding')`).
            The prefix `python3 /tmp/_helex_helper.py append <dest> ` is
            ~57 chars, so chunk_size=1500 → total ~1560 chars, well clear.
            This roughly doubles chunk count vs. 3500 (e.g. 12.5 KB script
            → ~12 chunks instead of 5) but is the price of reliable transport.
          * b64 chunks are 4-char-aligned so each decodes independently.
        """
        if not self._install_sandbox_helper():
            logger.error(
                "[github_adapter] _write_sandbox_file: helper install failed; "
                "cannot verify writes"
            )
            return False

        expected_total = len(content)
        # URL-safe encoding: standard base64's `+` character is URL-decoded
        # to a space by Azure ACI's exec transport, which then splits our
        # chunk into two argv tokens (observed: B64_LEN=507 vs sent=1500,
        # argv_diag=4 instead of 3).  urlsafe variant uses `-` and `_`.
        b64 = base64.urlsafe_b64encode(content).decode()
        chunk_size = (chunk_size // 4) * 4

        # Truncate via helper.
        t = self.exec(
            ["python3", self._SANDBOX_HELPER_PATH, "truncate", dest],
            timeout=15,
        )
        if "||TRUNC=OK||" not in self._strip_ansi(t.stdout or ""):
            logger.error(
                "[github_adapter] _write_sandbox_file: truncate failed dest=%s "
                "stdout=%r",
                dest, (t.stdout or "")[:200],
            )
            return False

        running_size = 0
        chunk_index = 0
        total_chunks = (len(b64) + chunk_size - 1) // chunk_size

        for i in range(0, len(b64), chunk_size):
            chunk = b64[i:i + chunk_size]
            chunk_index += 1

            chunk_ok = False
            for retry in range(1, max_chunk_retries + 1):
                r = self.exec(
                    ["python3", self._SANDBOX_HELPER_PATH, "append", dest, chunk],
                    timeout=20,
                )
                cleaned = self._strip_ansi(r.stdout or "")
                m = re.search(r"\|\|APP=(-?\d+)\|\|", cleaned)
                # Extract diagnostic markers for failure logging.
                argv_diag = re.search(r"\|\|ARGV_LEN=([^|]+)\|\|", cleaned)
                err_diag = re.search(r"\|\|APP_ERR=([^|]+)\|\|", cleaned)
                if m:
                    new_size = int(m.group(1))
                    if new_size > running_size:
                        running_size = new_size
                        chunk_ok = True
                        break
                    logger.warning(
                        "[github_adapter] _write_sandbox_file: chunk %d/%d "
                        "size=%d (no growth from %d) retry=%d/%d sent_b64=%d "
                        "argv_diag=%s app_err=%s",
                        chunk_index, total_chunks, new_size, running_size,
                        retry, max_chunk_retries, len(chunk),
                        argv_diag.group(1) if argv_diag else "missing",
                        err_diag.group(1) if err_diag else "missing",
                    )
                else:
                    logger.warning(
                        "[github_adapter] _write_sandbox_file: chunk %d/%d "
                        "no APP marker retry=%d/%d stdout=%r",
                        chunk_index, total_chunks, retry, max_chunk_retries,
                        cleaned[:300],
                    )
                time.sleep(0.3 * retry)

            if not chunk_ok:
                logger.error(
                    "[github_adapter] _write_sandbox_file: chunk %d/%d failed "
                    "after %d retries; aborting (dest=%s, bytes_written=%d/%d)",
                    chunk_index, total_chunks, max_chunk_retries,
                    dest, running_size, expected_total,
                )
                return False

        if running_size != expected_total:
            logger.error(
                "[github_adapter] _write_sandbox_file: final size mismatch "
                "dest=%s expected=%d actual=%d",
                dest, expected_total, running_size,
            )
            return False

        logger.info(
            "[github_adapter] _write_sandbox_file: dest=%s bytes=%d chunks=%d ok",
            dest, expected_total, total_chunks,
        )
        return True

    # ── Tree-sitter AST extraction ────────────────────────────────────────────
    def run_ast_extract(self, service_paths: list[str]) -> dict:
        """Run tree-sitter AST extraction inside the sandbox.

        Writes the script from ast_extractor.py to /tmp, then executes it with
        the service paths passed as a base64-encoded JSON argv token.  Output
        is a `||...||` framed base64 blob (same convention as kompose).

        Returns:
            {
              "tree_sitter_available": bool,
              "services": {
                "<service_path>": {
                  "entry_points": [...], "frameworks": [...],
                  "env_vars": {"required": [...], "optional": [...]},
                  "ports": [...], "cloud_sdk_calls": [...],
                  "files_scanned": int,
                }
              }
            }
        """
        if not self.clone_succeeded or not service_paths:
            return {"tree_sitter_available": False, "services": {}}

        # Script is pre-installed in the sandbox image at
        # /opt/helex/scripts/ — no runtime chunked write needed (see
        # Dockerfile.sandbox for the rationale).
        paths_b64 = base64.b64encode(
            json.dumps(service_paths).encode()
        ).decode()
        run_result = self.exec(
            ["python3", "/opt/helex/scripts/ast_extract.py", paths_b64],
            timeout=240,
        )
        raw = run_result.stdout or ""

        # ── Debug dump ────────────────────────────────────────────────────────
        try:
            from pathlib import Path as _Path
            _dbg_dir = _Path(__file__).resolve().parents[2] / "debug_output" / "ast_extract"
            _dbg_dir.mkdir(parents=True, exist_ok=True)
            _dbg_file = _dbg_dir / f"ast_{int(time.time())}.txt"
            _dbg_file.write_text(raw, encoding="utf-8", errors="replace")
        except Exception:
            pass

        # ── Read output file via chunked helper (avoids PTY corruption) ──────
        cleaned = self._strip_ansi(raw)
        m = re.search(r"\|\|AST_OUTPUT=([^|]+)\|\|", cleaned)
        if not m:
            logger.warning(
                "[github_adapter] run_ast_extract: no output-file marker, prefix=%r",
                raw[:300],
            )
            return {"tree_sitter_available": False, "services": {}}
        output_path = m.group(1).strip()
        data = self._read_sandbox_file(output_path)
        if data is None:
            logger.warning("[github_adapter] run_ast_extract: file read failed")
            return {"tree_sitter_available": False, "services": {}}
        try:
            doc = json.loads(data.decode("utf-8", errors="replace"))
        except Exception as exc:
            logger.warning("[github_adapter] run_ast_extract: JSON parse failed: %r", exc)
            return {"tree_sitter_available": False, "services": {}}

        if not isinstance(doc, dict):
            return {"tree_sitter_available": False, "services": {}}

        if doc.get("fatal_error"):
            logger.warning(
                "[github_adapter] run_ast_extract: sandbox script crashed:\n%s",
                doc["fatal_error"][:1500],
            )

        services = doc.get("services") or {}
        n_facts = sum(
            len(s.get("env_vars", {}).get("required", []))
            + len(s.get("env_vars", {}).get("optional", []))
            + len(s.get("ports", []))
            + len(s.get("frameworks", []))
            for s in services.values()
            if isinstance(s, dict)
        )
        logger.info(
            "[github_adapter] run_ast_extract: ts=%s, services=%d, facts=%d",
            doc.get("tree_sitter_available"), len(services), n_facts,
        )
        return doc

    # ── SCIP indexing (Phase 2: symbol + xref graph) ─────────────────────
    def run_scip_index(self, service_paths: list[str]) -> dict:
        """Run scip-{python,typescript,go} per service and return the parsed
        summary produced by the sandbox-side analyser.

        Returns:
            {
              "scip_available": bool,
              "scip_import_error": Optional[str],
              "services": {
                "<service_path>": {
                  "language": "python"|"typescript"|"go"|None,
                  "indexer_ok": bool,
                  "error": Optional[str],
                  "duration_ms": int,
                  "files_indexed": int,
                  "import_graph": {file: [imported_files]},
                  "external_refs": {file: [package_names]},
                  "call_graph": {caller_symbol: [callee_symbols]},
                  "cloud_sdk_call_sites": [...],
                  "entry_modules": [...],
                  "dead_deps": [...],
                }
              }
            }
        """
        if not self.clone_succeeded or not service_paths:
            return {"scip_available": False, "services": {}}

        # Script pre-installed in the sandbox image at /opt/helex/scripts/.
        paths_b64 = base64.b64encode(
            json.dumps(service_paths).encode()
        ).decode()
        # SCIP indexers do real work (type-check pass) — be generous on
        # timeout.  5 min per service is a soft cap; the indexer-side has
        # its own 10-min per-service timeout that we won't usually hit.
        run_result = self.exec(
            ["python3", "/opt/helex/scripts/scip_index.py", paths_b64],
            timeout=60 * (5 * max(1, len(service_paths))),
        )
        raw = run_result.stdout or ""

        try:
            from pathlib import Path as _Path
            _dbg_dir = _Path(__file__).resolve().parents[2] / "debug_output" / "scip_index"
            _dbg_dir.mkdir(parents=True, exist_ok=True)
            _dbg_file = _dbg_dir / f"scip_{int(time.time())}.txt"
            _dbg_file.write_text(raw, encoding="utf-8", errors="replace")
        except Exception:
            pass

        # SCIP output is gzip+base64 framed (`||GZ:...||`).  Gzip wrap is
        # essential: previous plain-base64 transport could lose 1-2 chars
        # over the WS for payloads >40 KB, bit-shifting the rest of the
        # stream into garbage.  Gzip's CRC + magic-bytes check turns that
        # silent corruption into a hard decode error we can surface.
        cleaned = self._strip_ansi(raw)
        m = re.search(r"\|\|GZ:(.*?)\|\|", cleaned, re.DOTALL)
        is_gz = True
        if not m:
            # Fallback for plain (non-gzipped) framing — useful if the
            # sandbox image hasn't been rebuilt yet with the gzip variant.
            m = re.search(r"\|\|(.*?)\|\|", cleaned, re.DOTALL)
            is_gz = False
        if not m:
            logger.warning(
                "[github_adapter] run_scip_index: no framed payload, prefix=%r",
                raw[:300],
            )
            return {"scip_available": False, "services": {}}
        b64body = re.sub(r"[^A-Za-z0-9+/]", "", m.group(1))
        b64body += "=" * ((4 - len(b64body) % 4) % 4)
        try:
            decoded_bytes = base64.b64decode(b64body)
            if is_gz:
                import gzip as _gz
                decoded_bytes = _gz.decompress(decoded_bytes)
            doc = json.loads(decoded_bytes.decode("utf-8", errors="replace"))
        except Exception as exc:
            logger.warning("[github_adapter] run_scip_index: decode failed: %r", exc)
            return {"scip_available": False, "services": {}}

        if not isinstance(doc, dict):
            return {"scip_available": False, "services": {}}

        if doc.get("fatal_error"):
            logger.warning(
                "[github_adapter] run_scip_index: sandbox script crashed:\n%s",
                doc["fatal_error"][:1500],
            )
        services = doc.get("services") or {}
        # Aggregate metrics across services for the one-line summary log.
        total_files = sum(
            s.get("files_indexed", 0) for s in services.values()
            if isinstance(s, dict)
        )
        total_edges = sum(
            sum(len(v) for v in (s.get("import_graph") or {}).values())
            for s in services.values() if isinstance(s, dict)
        )
        total_cloud = sum(
            len(s.get("cloud_sdk_call_sites") or [])
            for s in services.values() if isinstance(s, dict)
        )
        total_dead = sum(
            len(s.get("dead_deps") or [])
            for s in services.values() if isinstance(s, dict)
        )
        logger.info(
            "[github_adapter] run_scip_index: scip=%s services=%d "
            "files_indexed=%d import_edges=%d cloud_sites=%d dead_deps=%d",
            doc.get("scip_available"), len(services),
            total_files, total_edges, total_cloud, total_dead,
        )
        return doc

    # ── Config-file collection (Phase 3) ──────────────────────────────────
    def run_config_collect(self, service_paths: list[str]) -> dict:
        """Collect raw config files (application.yml, package.json, .env, …)
        per service.  Host-side parsing (see config_parser.parse_config_facts)
        consumes this output.

        Returns:
            {
              "services": {
                "<service_path>": {
                  "files": {"<rel_path>": "<b64_content>"},
                  "files_seen": [...]
                }
              }
            }
        """
        if not self.clone_succeeded or not service_paths:
            return {"services": {}}

        # Script pre-installed in the sandbox image at /opt/helex/scripts/.
        paths_b64 = base64.b64encode(
            json.dumps(service_paths).encode()
        ).decode()
        run_result = self.exec(
            ["python3", "/opt/helex/scripts/config_collect.py", paths_b64],
            timeout=60,
        )
        raw = run_result.stdout or ""

        try:
            from pathlib import Path as _Path
            _dbg_dir = _Path(__file__).resolve().parents[2] / "debug_output" / "config_collect"
            _dbg_dir.mkdir(parents=True, exist_ok=True)
            _dbg_file = _dbg_dir / f"config_{int(time.time())}.txt"
            _dbg_file.write_text(raw, encoding="utf-8", errors="replace")
        except Exception:
            pass

        cleaned = self._strip_ansi(raw)
        m = re.search(r"\|\|CONFIG_OUTPUT=([^|]+)\|\|", cleaned)
        if not m:
            logger.warning(
                "[github_adapter] run_config_collect: no output-file marker, prefix=%r",
                raw[:300],
            )
            return {"services": {}}
        output_path = m.group(1).strip()
        data = self._read_sandbox_file(output_path)
        if data is None:
            logger.warning("[github_adapter] run_config_collect: file read failed")
            return {"services": {}}
        try:
            doc = json.loads(data.decode("utf-8", errors="replace"))
        except Exception as exc:
            logger.warning("[github_adapter] run_config_collect: JSON parse failed: %r", exc)
            return {"services": {}}

        if not isinstance(doc, dict):
            return {"services": {}}

        if doc.get("fatal_error"):
            logger.warning(
                "[github_adapter] run_config_collect: sandbox script crashed:\n%s",
                doc["fatal_error"][:1500],
            )

        services = doc.get("services") or {}
        total_files = sum(
            len((s or {}).get("files") or {}) for s in services.values()
        )
        logger.info(
            "[github_adapter] run_config_collect: services=%d files_collected=%d",
            len(services), total_files,
        )
        return doc

    # ── Phase 4: cross-service edges via semgrep ─────────────────────────
    def run_edge_extract(self, service_paths: list[str]) -> dict:
        """Run semgrep edge-finder rules per service, return raw findings.

        Output (matches edge_finder.py's contract):
            {
              "rules_ok": bool,
              "services": {
                "<path>": {
                  "findings": [{rule_id, protocol, lib, direction, file,
                                line, url_metavar, url_value, snippet}, ...],
                  "files_scanned": int,
                  "duration_ms":   int,
                  "error":         Optional[str],
                }
              }
            }
        Host-side resolver (in agent.py) maps these findings to
        ServiceEdge / messaging_topology entries.
        """
        if not self.clone_succeeded or not service_paths:
            return {"rules_ok": False, "services": {}}

        paths_b64 = base64.b64encode(
            json.dumps(service_paths).encode()
        ).decode()
        # Semgrep per service takes 5-60s for a medium codebase; 5 min/svc
        # is a generous soft cap.
        run_result = self.exec(
            ["python3", "/opt/helex/scripts/edge_finder.py", paths_b64],
            timeout=60 * (5 * max(1, len(service_paths))),
        )
        raw = run_result.stdout or ""

        try:
            from pathlib import Path as _Path
            _dbg_dir = _Path(__file__).resolve().parents[2] / "debug_output" / "edge_extract"
            _dbg_dir.mkdir(parents=True, exist_ok=True)
            _dbg_file = _dbg_dir / f"edges_{int(time.time())}.txt"
            _dbg_file.write_text(raw, encoding="utf-8", errors="replace")
        except Exception:
            pass

        cleaned = self._strip_ansi(raw)
        m = re.search(r"\|\|GZ:(.*?)\|\|", cleaned, re.DOTALL)
        is_gz = True
        if not m:
            m = re.search(r"\|\|(.*?)\|\|", cleaned, re.DOTALL)
            is_gz = False
        if not m:
            logger.warning(
                "[github_adapter] run_edge_extract: no framed payload, prefix=%r",
                raw[:300],
            )
            return {"rules_ok": False, "services": {}}
        b64body = re.sub(r"[^A-Za-z0-9+/]", "", m.group(1))
        b64body += "=" * ((4 - len(b64body) % 4) % 4)
        try:
            decoded = base64.b64decode(b64body)
            if is_gz:
                import gzip as _gz
                decoded = _gz.decompress(decoded)
            doc = json.loads(decoded.decode("utf-8", errors="replace"))
        except Exception as exc:
            logger.warning("[github_adapter] run_edge_extract: decode failed: %r", exc)
            return {"rules_ok": False, "services": {}}

        if not isinstance(doc, dict):
            return {"rules_ok": False, "services": {}}

        if doc.get("fatal_error"):
            logger.warning(
                "[github_adapter] run_edge_extract: sandbox script crashed:\n%s",
                doc["fatal_error"][:1500],
            )

        services = doc.get("services") or {}
        total_findings = sum(
            len((s or {}).get("findings") or []) for s in services.values()
        )
        logger.info(
            "[github_adapter] run_edge_extract: services=%d findings=%d",
            len(services), total_findings,
        )
        return doc

    def run_route_extract(self, service_paths: list[str]) -> dict:
        """Run semgrep route-finder rules per service (Phase 6A).

        Output (matches route_finder.py's contract):
            {
              "rules_ok": bool,
              "services": {
                "<path>": {
                  "findings": [{rule_id, kind, fw, method, path, file,
                                line, snippet}, ...],
                  "files_scanned": int, "duration_ms": int,
                  "error": Optional[str],
                }
              }
            }
        Host-side route_resolver turns these into the route table +
        Ingress prefixes + health endpoints.
        """
        if not self.clone_succeeded or not service_paths:
            return {"rules_ok": False, "services": {}}

        paths_b64 = base64.b64encode(
            json.dumps(service_paths).encode()
        ).decode()
        run_result = self.exec(
            ["python3", "/opt/helex/scripts/route_finder.py", paths_b64],
            timeout=60 * (5 * max(1, len(service_paths))),
        )
        raw = run_result.stdout or ""

        try:
            from pathlib import Path as _Path
            _dbg_dir = _Path(__file__).resolve().parents[2] / "debug_output" / "route_extract"
            _dbg_dir.mkdir(parents=True, exist_ok=True)
            _dbg_file = _dbg_dir / f"routes_{int(time.time())}.txt"
            _dbg_file.write_text(raw, encoding="utf-8", errors="replace")
        except Exception:
            pass

        cleaned = self._strip_ansi(raw)
        m = re.search(r"\|\|GZ:(.*?)\|\|", cleaned, re.DOTALL)
        is_gz = True
        if not m:
            m = re.search(r"\|\|(.*?)\|\|", cleaned, re.DOTALL)
            is_gz = False
        if not m:
            logger.warning(
                "[github_adapter] run_route_extract: no framed payload, prefix=%r",
                raw[:300],
            )
            return {"rules_ok": False, "services": {}}
        b64body = re.sub(r"[^A-Za-z0-9+/]", "", m.group(1))
        b64body += "=" * ((4 - len(b64body) % 4) % 4)
        try:
            decoded = base64.b64decode(b64body)
            if is_gz:
                import gzip as _gz
                decoded = _gz.decompress(decoded)
            doc = json.loads(decoded.decode("utf-8", errors="replace"))
        except Exception as exc:
            logger.warning("[github_adapter] run_route_extract: decode failed: %r", exc)
            return {"rules_ok": False, "services": {}}

        if not isinstance(doc, dict):
            return {"rules_ok": False, "services": {}}

        if doc.get("fatal_error"):
            logger.warning(
                "[github_adapter] run_route_extract: sandbox script crashed:\n%s",
                doc["fatal_error"][:1500],
            )

        services = doc.get("services") or {}
        total_findings = sum(
            len((s or {}).get("findings") or []) for s in services.values()
        )
        logger.info(
            "[github_adapter] run_route_extract: services=%d findings=%d",
            len(services), total_findings,
        )
        return doc

    def run_storage_extract(self, service_paths: list[str]) -> dict:
        """Run semgrep storage-finder rules per service (Phase 6C T2).

        Output (matches storage_finder.py's contract):
            {
              "rules_ok": bool,
              "services": {
                "<path>": {
                  "findings": [{rule_id, kind, subtype, path, file,
                                line, snippet}, ...],
                  "files_scanned": int, "duration_ms": int,
                  "error": Optional[str],
                }
              }
            }
        Host-side storage_resolver fuses these (with config-mined
        signals) into StorageSpec / volume_mounts.
        """
        if not self.clone_succeeded or not service_paths:
            return {"rules_ok": False, "services": {}}

        paths_b64 = base64.b64encode(
            json.dumps(service_paths).encode()
        ).decode()
        run_result = self.exec(
            ["python3", "/opt/helex/scripts/storage_finder.py", paths_b64],
            timeout=60 * (5 * max(1, len(service_paths))),
        )
        raw = run_result.stdout or ""

        try:
            from pathlib import Path as _Path
            _dbg_dir = _Path(__file__).resolve().parents[2] / "debug_output" / "storage_extract"
            _dbg_dir.mkdir(parents=True, exist_ok=True)
            _dbg_file = _dbg_dir / f"storage_{int(time.time())}.txt"
            _dbg_file.write_text(raw, encoding="utf-8", errors="replace")
        except Exception:
            pass

        cleaned = self._strip_ansi(raw)
        m = re.search(r"\|\|GZ:(.*?)\|\|", cleaned, re.DOTALL)
        is_gz = True
        if not m:
            m = re.search(r"\|\|(.*?)\|\|", cleaned, re.DOTALL)
            is_gz = False
        if not m:
            logger.warning(
                "[github_adapter] run_storage_extract: no framed payload, prefix=%r",
                raw[:300],
            )
            return {"rules_ok": False, "services": {}}
        b64body = re.sub(r"[^A-Za-z0-9+/]", "", m.group(1))
        b64body += "=" * ((4 - len(b64body) % 4) % 4)
        try:
            decoded = base64.b64decode(b64body)
            if is_gz:
                import gzip as _gz
                decoded = _gz.decompress(decoded)
            doc = json.loads(decoded.decode("utf-8", errors="replace"))
        except Exception as exc:
            logger.warning("[github_adapter] run_storage_extract: decode failed: %r", exc)
            return {"rules_ok": False, "services": {}}

        if not isinstance(doc, dict):
            return {"rules_ok": False, "services": {}}

        if doc.get("fatal_error"):
            logger.warning(
                "[github_adapter] run_storage_extract: sandbox script crashed:\n%s",
                doc["fatal_error"][:1500],
            )

        services = doc.get("services") or {}
        total_findings = sum(
            len((s or {}).get("findings") or []) for s in services.values()
        )
        logger.info(
            "[github_adapter] run_storage_extract: services=%d findings=%d",
            len(services), total_findings,
        )
        return doc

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
            kwargs={"ping_interval": 0, "sslopt": _ws_sslopt()},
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

    async def commit_fixes(
        self,
        repo_url: str,
        fixes: list[dict],
        branch: str = "nephelix/security-fixes",
        commit_message: str = "",
        open_pr: bool = True,
    ) -> dict:
        """Apply approved LLM-proposed fixes to the repo and commit them to a
        branch on GitHub, optionally opening a pull request.

        `fixes` — each item: {"file": <repo-relative path>, "before": <snippet>,
        "after": <snippet>}. Multiple fixes for the same file are applied in
        order; a fix whose `before` snippet no longer matches is skipped and
        reported, never silently dropped.

        All changes land in a SINGLE commit via the Git Data API. Returns
        {branch, commit_sha, commit_url, pr_url, applied, skipped}.
        """
        owner, repo = self.parse_owner_repo(repo_url)
        api = f"{GITHUB_API_BASE}/repos/{owner}/{repo}"
        applied: list[str] = []
        skipped: list[dict] = []

        async with self.get_client() as client:
            # ── 1. Resolve the default branch + its head commit/tree ──────────
            r = await client.get(api)
            r.raise_for_status()
            base_branch = r.json().get("default_branch", "main")

            r = await client.get(f"{api}/git/ref/heads/{base_branch}")
            r.raise_for_status()
            base_sha = r.json()["object"]["sha"]

            r = await client.get(f"{api}/git/commits/{base_sha}")
            r.raise_for_status()
            base_tree = r.json()["tree"]["sha"]

            # ── 2. Apply each file's fixes, create a blob per changed file ────
            by_file: dict[str, list[dict]] = {}
            for fx in fixes:
                by_file.setdefault((fx.get("file") or "").strip(), []).append(fx)

            tree_entries: list[dict] = []
            for path, file_fixes in by_file.items():
                if not path:
                    skipped.append({"file": "", "reason": "missing file path"})
                    continue

                cr = await client.get(f"{api}/contents/{path}",
                                      params={"ref": base_sha})
                if cr.status_code == 404:
                    skipped.append({"file": path, "reason": "file not found in repo"})
                    continue
                cr.raise_for_status()
                content = b64decode(cr.json()["content"]).decode(
                    "utf-8", errors="replace")

                changed = False
                for fx in file_fixes:
                    content, ok, reason = _apply_fix(
                        content, fx.get("before", ""), fx.get("after", ""))
                    if ok:
                        changed = True
                    else:
                        skipped.append({"file": path, "reason": reason})
                if not changed:
                    continue

                br = await client.post(
                    f"{api}/git/blobs",
                    json={"content": content, "encoding": "utf-8"},
                )
                br.raise_for_status()
                tree_entries.append({
                    "path": path, "mode": "100644", "type": "blob",
                    "sha": br.json()["sha"],
                })
                applied.append(path)

            if not tree_entries:
                logger.info("[github_adapter] commit_fixes: nothing applied")
                return {
                    "branch": branch, "commit_sha": None, "commit_url": None,
                    "pr_url": None, "applied": [], "skipped": skipped,
                }

            # ── 3. New tree → commit → branch ref ────────────────────────────
            tr = await client.post(
                f"{api}/git/trees",
                json={"base_tree": base_tree, "tree": tree_entries},
            )
            tr.raise_for_status()
            new_tree = tr.json()["sha"]

            msg = commit_message or (
                f"Apply {len(applied)} security fix"
                f"{'es' if len(applied) != 1 else ''} [nephelix]"
            )
            cm = await client.post(
                f"{api}/git/commits",
                json={"message": msg, "tree": new_tree, "parents": [base_sha]},
            )
            cm.raise_for_status()
            commit = cm.json()
            commit_sha = commit["sha"]

            # Create the branch, or fast-forward it if it already exists.
            nr = await client.post(
                f"{api}/git/refs",
                json={"ref": f"refs/heads/{branch}", "sha": commit_sha},
            )
            if nr.status_code == 422:                       # ref already exists
                nr = await client.patch(
                    f"{api}/git/refs/heads/{branch}",
                    json={"sha": commit_sha, "force": True},
                )
            nr.raise_for_status()

            # ── 4. Optionally open a pull request ────────────────────────────
            pr_url = None
            if open_pr:
                pr = await client.post(f"{api}/pulls", json={
                    "title": "Security fixes (nephelix)",
                    "head": branch,
                    "base": base_branch,
                    "body": "Automated security fixes applied to:\n"
                            + "\n".join(f"- `{p}`" for p in applied),
                })
                if pr.status_code in (200, 201):
                    pr_url = pr.json().get("html_url")
                elif pr.status_code == 422:
                    # A PR for this head already exists — return it.
                    ex = await client.get(
                        f"{api}/pulls",
                        params={"head": f"{owner}:{branch}", "state": "open"},
                    )
                    if ex.status_code == 200 and ex.json():
                        pr_url = ex.json()[0].get("html_url")

        logger.info(
            "[github_adapter] commit_fixes: %d file(s) committed to %s "
            "(%d skipped)", len(applied), branch, len(skipped),
        )
        return {
            "branch": branch,
            "commit_sha": commit_sha,
            "commit_url": commit.get("html_url"),
            "pr_url": pr_url,
            "applied": applied,
            "skipped": skipped,
        }

    async def commit_files(
        self,
        repo_url: str,
        files: dict[str, str],
        branch: str = "nephelix/generated-iac",
        commit_message: str = "",
        open_pr: bool = True,
        base_dir: str = "",
    ) -> dict:
        """Commit a set of NEW/OVERWRITE files (the pipeline's GENERATED
        artifacts — Terraform, Dockerfiles, K8s manifests, Helm) to a branch on
        GitHub, optionally opening a pull request.

        `files` — {repo-relative path: content}. Unlike `commit_fixes`, these are
        written wholesale (create or replace) — there's no before/after
        matching. `base_dir`, when set, is prepended to every path (e.g.
        "deploy/") so generated files land in a dedicated folder instead of
        colliding with the repo root.

        All files land in a SINGLE commit via the Git Data API. Returns
        {branch, commit_sha, commit_url, pr_url, committed, skipped}.
        """
        owner, repo = self.parse_owner_repo(repo_url)
        api = f"{GITHUB_API_BASE}/repos/{owner}/{repo}"
        prefix = (base_dir or "").strip().strip("/")
        committed: list[str] = []
        skipped: list[dict] = []

        async with self.get_client() as client:
            # ── 1. Resolve the default branch + its head commit/tree ──────────
            r = await client.get(api)
            r.raise_for_status()
            base_branch = r.json().get("default_branch", "main")

            r = await client.get(f"{api}/git/ref/heads/{base_branch}")
            r.raise_for_status()
            base_sha = r.json()["object"]["sha"]

            r = await client.get(f"{api}/git/commits/{base_sha}")
            r.raise_for_status()
            base_tree = r.json()["tree"]["sha"]

            # ── 2. One blob per file → tree entries ──────────────────────────
            tree_entries: list[dict] = []
            for path, content in files.items():
                p = (path or "").strip().lstrip("/")
                if not p:
                    skipped.append({"file": path, "reason": "empty path"})
                    continue
                full = f"{prefix}/{p}" if prefix else p
                try:
                    br = await client.post(
                        f"{api}/git/blobs",
                        json={"content": content or "", "encoding": "utf-8"},
                    )
                    br.raise_for_status()
                    tree_entries.append({
                        "path": full, "mode": "100644", "type": "blob",
                        "sha": br.json()["sha"],
                    })
                    committed.append(full)
                except Exception as exc:
                    skipped.append({"file": full, "reason": str(exc)})

            if not tree_entries:
                logger.info("[github_adapter] commit_files: nothing to commit")
                return {
                    "branch": branch, "commit_sha": None, "commit_url": None,
                    "pr_url": None, "committed": [], "skipped": skipped,
                }

            # ── 3. New tree → commit → branch ref ────────────────────────────
            tr = await client.post(
                f"{api}/git/trees",
                json={"base_tree": base_tree, "tree": tree_entries},
            )
            tr.raise_for_status()
            new_tree = tr.json()["sha"]

            msg = commit_message or (
                f"Add {len(committed)} generated infrastructure artifact"
                f"{'s' if len(committed) != 1 else ''} [nephelix]"
            )
            cm = await client.post(
                f"{api}/git/commits",
                json={"message": msg, "tree": new_tree, "parents": [base_sha]},
            )
            cm.raise_for_status()
            commit = cm.json()
            commit_sha = commit["sha"]

            nr = await client.post(
                f"{api}/git/refs",
                json={"ref": f"refs/heads/{branch}", "sha": commit_sha},
            )
            if nr.status_code == 422:                       # ref already exists
                nr = await client.patch(
                    f"{api}/git/refs/heads/{branch}",
                    json={"sha": commit_sha, "force": True},
                )
            nr.raise_for_status()

            # ── 4. Optionally open a pull request ────────────────────────────
            pr_url = None
            if open_pr:
                pr = await client.post(f"{api}/pulls", json={
                    "title": "Generated infrastructure (nephelix)",
                    "head": branch,
                    "base": base_branch,
                    "body": "Pipeline-generated IaC artifacts:\n"
                            + "\n".join(f"- `{p}`" for p in committed),
                })
                if pr.status_code in (200, 201):
                    pr_url = pr.json().get("html_url")
                elif pr.status_code == 422:                 # PR already open
                    ex = await client.get(
                        f"{api}/pulls",
                        params={"head": f"{owner}:{branch}", "state": "open"},
                    )
                    if ex.status_code == 200 and ex.json():
                        pr_url = ex.json()[0].get("html_url")

        logger.info(
            "[github_adapter] commit_files: %d file(s) committed to %s (%d skipped)",
            len(committed), branch, len(skipped),
        )
        return {
            "branch": branch,
            "commit_sha": commit_sha,
            "commit_url": commit.get("html_url"),
            "pr_url": pr_url,
            "committed": committed,
            "skipped": skipped,
        }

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