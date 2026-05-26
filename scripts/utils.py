import httpx
import time 
from backend.shared.config import settings

PROVIDER_REPOS = {
    "aws":     ("hashicorp/terraform-provider-aws",     "website/docs/r"),
    "google":  ("hashicorp/terraform-provider-google",  "website/docs/r"),
    "azurerm": ("hashicorp/terraform-provider-azurerm", "website/docs/r")
}

def _gh_headers() -> dict[str, str]:
    headers = {"Accept": "application/vnd.github.v3+json"}
    if settings.GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {settings.GITHUB_TOKEN}"
    return headers


def _fetch_tree(repo: str, tree_sha: str, recursive: bool = False) -> dict:
    """Fetch a Git tree object from GitHub by its SHA (or a ref like `main`)."""
    url = f"https://api.github.com/repos/{repo}/git/trees/{tree_sha}"
    if recursive:
        url += "?recursive=1"
    r = httpx.get(url, headers=_gh_headers(), timeout=60)
    r.raise_for_status()
    return r.json()


def _resolve_subtree_sha(repo: str, path: str) -> str | None:
    """Walk down to the SHA of a specific subdirectory by traversing one
    tree per path component.

    Needed because the recursive Trees API gets truncated for huge repos
    (terraform-provider-azurerm in particular), and the truncated payload
    can omit the very directory we care about. Walking ensures we always
    end up with the leaf tree of `path` in a bounded number of small calls.
    """
    parts = [p for p in path.strip("/").split("/") if p]
    try:
        current = _fetch_tree(repo, "main")
    except Exception as e:
        print(f"[resource_discovery] root tree fetch failed for {repo}: {e}")
        return None
    for segment in parts:
        match = next(
            (e for e in current.get("tree", [])
             if e.get("path") == segment and e.get("type") == "tree"),
            None,
        )
        if match is None:
            print(
                f"[resource_discovery] could not find '{segment}' under "
                f"{repo}@{path}"
            )
            return None
        try:
            current = _fetch_tree(repo, match["sha"])
        except Exception as e:
            print(
                f"[resource_discovery] subtree fetch failed for {repo}/{segment}: {e}"
            )
            return None
    return current.get("sha") or None


def discover_all_resources(provider: str) -> list[str]:
    """List every resource doc file under the provider's docs directory.

    Walks down to the docs subdir via the Git Trees API rather than calling
    `/contents/<path>` (silent 1000-entry cap) or `trees/main?recursive=1`
    (7 MB / 100k cap that truncates terraform-provider-azurerm's full tree
    before reaching `website/docs/r/`). The leaf tree is small for every
    provider, so this works uniformly.
    """
    repo, docs_path = PROVIDER_REPOS[provider]
    leaf_sha = _resolve_subtree_sha(repo, docs_path)
    if leaf_sha is None:
        return []

    try:
        leaf = _fetch_tree(repo, leaf_sha)
    except Exception as e:
        print(f"[resource_discovery] leaf tree fetch failed for {provider}: {e}")
        return []

    if leaf.get("truncated"):
        # Single-directory tree truncation is virtually impossible for the
        # provider docs dirs (low thousands of entries), but warn if it
        # ever happens so the KB build doesn't silently lose resources.
        print(
            f"[resource_discovery] WARNING: {provider} leaf tree at {docs_path} "
            "is truncated; some resource docs may be missing."
        )

    extensions = (".html.markdown", ".markdown", ".md")
    resources: list[str] = []
    for entry in leaf.get("tree", []):
        if entry.get("type") != "blob":
            continue
        filename = entry.get("path", "")
        for ext in extensions:
            if filename.endswith(ext):
                filename = filename[: -len(ext)]
                break
        else:
            continue
        prefix = f"{provider}_"
        if filename.startswith(prefix):
            filename = filename[len(prefix):]
        # `d_*` files are data-source docs, not resources.
        if filename.startswith("d_"):
            continue
        resources.append(filename)

    return sorted(set(resources))