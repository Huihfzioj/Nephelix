from backend.vcs_adapter.base import BaseVCSAdapter
from backend.vcs_adapter.github import GitHubAdapter

def get_vcs_adapter(url: str) -> BaseVCSAdapter:
    url_lower = url.strip().lower()
    if "github.com" in url_lower:
        return GitHubAdapter()
    else:
        return BaseVCSAdapter()