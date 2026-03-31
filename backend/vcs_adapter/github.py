from __future__ import annotations
import logging
import os 
import time 
import uuid
from azure.mgmt.containerinstance import ContainerInstanceManagementClient
from azure.mgmt.containerinstance.models import (
    Container,
    ContainerGroup,
    ContainerGroupRestartPolicy,
    EnvironmentVariable,
    ImageRegistryCredential,
    OperatingSystemTypes,
    ResourceRequests,
    ResourceRequirements
)
from azure.identity import DefaultAzureCredential
import fnmatch
import re
import httpx
import asyncio
from base64 import b64decode
from backend.vcs_adapter.base import BaseVCSAdapter, RepoFile, RepoMeta
from backend.shared.config import settings

logger = logging.getLogger(__name__)
GITHUB_API_BASE = "https://api.github.com"

# Azure config
AZURE_SUBSCRIPTION_ID = settings.AZURE_SUBSCRIPTION_ID
AZURE_RESOURCE_GROUP  = os.environ.get("AZURE_RESOURCE_GROUP",  "helexia-sandbox-rg")
AZURE_LOCATION        = os.environ.get("AZURE_LOCATION",        "austriaeast")

# Sandbox container image — minimal image that just runs git clone
SANDBOX_IMAGE         = os.environ.get("SANDBOX_IMAGE", "alpine/git:latest")
SANDBOX_ACR_SERVER    = os.environ.get("SANDBOX_ACR_SERVER",  "")
SANDBOX_ACR_USERNAME  = os.environ.get("SANDBOX_ACR_USERNAME", "")
SANDBOX_ACR_PASSWORD  = os.environ.get("SANDBOX_ACR_PASSWORD", "")

SANDBOX_CPU_CORES     = 0.5
SANDBOX_MEMORY_GB     = 1.0
SANDBOX_TIMEOUT_S     = 180

class GitHubAdapter(BaseVCSAdapter):

    def __init__(self, token: str = ""):
        self.token = token
        self.credential = DefaultAzureCredential()
        self.aci_client = ContainerInstanceManagementClient(self.credential, AZURE_SUBSCRIPTION_ID)
        self.container_name: str | None = None
        self.clone_successed: bool = False
    
    def headers(self) -> dict:
        h = {
            "Accept":               "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "helexia-app"
        }
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h
    
    def get_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(headers=self.headers(), timeout=15, follow_redirects=True)

    def clone(self, url: str, token: str = "") -> bool:
        self.container_name = f"helexia-clone-{uuid.uuid4().hex[:12]}"
        self.clone_successed = False
        logger.info(f"[github_adapter] launching sandbox container"
                    f"{self.container_name} for {self.mask_url(url)}")
        
        auth_url = self.build_auth_url(url, token)
        clone_cmd = f"""
        git clone --depth 1 {auth_url} /repo \
        && echo 'CLONE_SUCCESS' \
        || (echo 'CLONE_FAILURE' && exit 1)
        """
        
        env_vars = []
        if token:
            env_vars.append(
                EnvironmentVariable(name="GITHUB_TOKEN", secure_value=token)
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
                resource_group_name=AZURE_RESOURCE_GROUP,
                container_group_name=self.container_name,
                container_group=container_group
            )
            poller.result()
            logger.info(f"[github_adapter] container {self.container_name} created")
            self.clone_successed = self.wait_for_completion()
            return self.clone_successed
        
        except Exception as e:
            logger.error(f"[github_adapter] clone failed : {e}")
            return False
        
    def verify(self) -> bool:
        if not self.container_name:
            logger.error("[github_adapter] verify called before clone")
            return False

        if not self.clone_successed:
            logger.error("[github_adapter] clone failed (exit code != 0)")
            logs = self.get_logs()
            logger.error(f"Last logs:\n{logs[-300:]}")
            return False

        logger.info("[github_adapter] clone verified successfully")
        return True
    
    def destroy(self) -> None:
        if not self.container_name:
            return 
        try:
            self.aci_client.container_groups.begin_delete(
                AZURE_RESOURCE_GROUP,
                self.container_name
            ).result()
            logger.info(f"[github_adapter] {self.container_name} destroyed")
        
        except Exception as e:
            logger.error(f"[github_adapter] failed to destroy container {self.container_name} : {e}")
        
        finally:
            self.container_name = None
            self.clone_successed = False
    
    def wait_for_completion(self) -> bool:
        """Polls the container every 5 sec until it reaches terminated state."""
        deadline = time.time() + SANDBOX_TIMEOUT_S

        while time.time() < deadline:
            try:
                group = self.aci_client.container_groups.get(
                    AZURE_RESOURCE_GROUP,
                    self.container_name
                )
                container = group.containers[0]
                state_view = container.instance_view

                if state_view and state_view.current_state:
                    current = state_view.current_state
                    if current.state == "Terminated":
                        exit_code = current.exit_code
                        logger.info(
                            f"[github_adapter] container terminated"
                        )
                        return exit_code == 0
            
            except Exception as e:
                logger.warning(f"[github_adapter] polling error: {e}")
            
            time.sleep(5)
        
        logger.error(f"[github_adapter] container timed out after {SANDBOX_TIMEOUT_S}s")
        return False
    
    def get_logs(self) -> str:
        try:
            logs = self.aci_client.containers.list_logs(
                AZURE_RESOURCE_GROUP,
                self.container_name,
                self.container_name
            )
            return logs.content or ""
        except Exception as e:
            logger.warning(f"[github_adapter] could not retrieve logs: {e}")
            return ""
        
    def build_auth_url(self, url: str, token: str) -> str:
        url = url.strip()
        if url.startswith("git@github.com:"):
            url = "https://github.com/" + url[len("git@github.com:"):]

        if not url.endswith(".git"):
            url += ".git"
            
        if token:
            return "https://github.com/" + url[len("git@github.com:"):]
        return url
    
    def mask_url(self, url: str) -> str:
        return url.split("@")[-1] if "@" in url else url
    
    async def get_repo_meta(self, repo_url: str) -> RepoMeta:
        owner, repo = self.parse_owner_repo(repo_url)
        async with self.get_client() as client:
            repo_r, lang_r, topic_r = await asyncio.gather(
                client.get(f"{GITHUB_API_BASE}/repos/{owner}/{repo}"),
                client.get(f"{GITHUB_API_BASE}/repos/{owner}/{repo}/languages"),
                client.get(
                    f"{GITHUB_API_BASE}/repos/{owner}/{repo}/topics",
                    headers={**self.headers(),
                             "Accept": "application/vnd.github.mercy-preview+json"}
                )
            )
        repo_r.raise_for_status()
        data = repo_r.json()
        return RepoMeta(
            name=data["name"],
            description=data.get("description"),
            topics=topic_r.json().get("names", []) if topic_r.is_success else [],
            default_branch=data.get("default_branch", "main"),
            languages=lang_r.json() if lang_r.is_success else {},
            stars=data.get("stargazers_count", 0),
            is_fork=data.get("fork", False)
        )
    
    async def list_files(self, repo_url: str, path: str = "") -> list[RepoFile]:
        owner, repo = self.parse_owner_repo(repo_url)
        async with self.get_client() as client:
            r = await client.get(
                f"{GITHUB_API_BASE}/repos/{owner}/{repo}/git/trees/HEAD",
                params={"recursive": "1"}
            )
        r.raise_for_status()
        payload = r.json()
        if payload.get("truncated"):
            logger.warning("[github_adapter] tree truncated for %s — large repo", repo_url)
        tree = payload.get("tree", [])
        return [
            RepoFile(path=item["path"])
            for item in tree 
            if item["type"] == "blob"
            and (not path or item["path"].startswith(path))
        ]
    
    async def read_file(self, repo_url: str , path: str) -> str | None:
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
            
    async def find_files(self, repo_url, pattern):
        all_files = await self.list_files(repo_url)
        matched = [f for f in all_files if fnmatch.fnmatch(f.path, pattern)]
        return matched
    
    @staticmethod
    def parse_owner_repo(repo_url: str) -> tuple[str, str]:
        m = re.search(r"github\.com[/:]([^/]+)/([^/\s]+?)(?:\.git)?$", repo_url)
        if not m:
            raise ValueError(f"Cannot parse GitHub URL: {repo_url}")
        return m.group(1), m.group(2)