import httpx
import time 
from backend.shared.config import settings

PROVIDER_REPOS = {
    "aws":     ("hashicorp/terraform-provider-aws",     "website/docs/r"),
    "google":  ("hashicorp/terraform-provider-google",  "website/docs/r"),
    "azurerm": ("hashicorp/terraform-provider-azurerm", "website/docs/r")
}

def discover_all_resources(provider: str) -> list[str]:
    repo, docs_path = PROVIDER_REPOS[provider]
    url     = f"https://api.github.com/repos/{repo}/contents/{docs_path}"
    headers = {"Accept": "application/vnd.github.v3+json"}
    if settings.GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {settings.GITHUB_TOKEN}"
    
    try:
        r = httpx.get(url, headers=headers, timeout=30)
        r.raise_for_status()
    except Exception as e:
        print(f"[resource_discovery] failed to list {provider} resources: {e}")
        return []
    
    resources = []
    for entry in r.json():
        if entry["type"] != "file":
            continue
        filename = entry["name"]
        for ext in (".html.markdown", ".markdown", ".md"):
            if filename.endswith(ext):
                filename = filename[: -len(ext)]
                break
        prefix = f"{provider}_"
        if filename.startswith(prefix):
            filename = filename[len(prefix):]

        if filename.startswith("d_"):
            continue

        resources.append(filename)
    
    return sorted(resources)