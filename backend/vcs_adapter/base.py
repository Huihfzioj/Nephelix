from abc import ABC, abstractmethod
from dataclasses import dataclass, field

@dataclass
class FileTree:
    files: dict[str, str]
    root: str

@dataclass
class RepoFile:
    path: str
    content: str | None = None

@dataclass
class RepoMeta:
    name: str
    description: str | None
    topics: list[str]
    default_branch: str
    languages: dict[str, int]
    stars: int 
    is_fork: bool

@dataclass
class ExecResult:
    stdout: str
    stderr: str
    exit_code: int

    @property
    def ok(self) -> bool:
        return self.exit_code == 0

class BaseVCSAdapter(ABC):

    @abstractmethod
    def clone(self, url: str, token: str = "") -> bool:
        """
        Clone the repo into an isolated env.
        Returns True if cloned successfully, False otherwise"""
        pass

    @abstractmethod
    def verify(self) -> bool:
        """
        Verify that the cloned repo is accessible and non-empty"""
        pass

    @abstractmethod
    def destroy(self) -> None:
        """
        Destroy the isolated env."""
        pass

    @abstractmethod
    async def get_repo_meta(self, repo_url: str) -> RepoMeta:
        pass

    @abstractmethod
    async def list_files(self, repo_url: str, path: str = "") -> list[RepoFile]:
        pass

    @abstractmethod
    async def read_file(self, repo_url: str, path: str) -> str | None:
        pass

    @abstractmethod
    async def find_files(self, repo_url: str, pattern: str) -> list[RepoFile]:
        pass 