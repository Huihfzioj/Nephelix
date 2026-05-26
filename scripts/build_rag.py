import httpx
import re
import json
import time
from pathlib import Path
import chromadb
from chromadb.utils.embedding_functions import SentenceTransformerEmbeddingFunction
import sys
from pathlib import Path

#TODO : rebuild the vector db 

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

sys.path.insert(0, str(Path(__file__).resolve().parent))
from utils import discover_all_resources

VECTOR_DB_PATH = "./vector_db"

PROVIDER_REPOS = {
    "aws":     ("hashicorp/terraform-provider-aws",     "website/docs/r"),
    "google":  ("hashicorp/terraform-provider-google",  "website/docs/r"),
    "azurerm": ("hashicorp/terraform-provider-azurerm", "website/docs/r"),
}

def fetch_resource_doc(provider: str, resource: str) -> str | None:
    """Fetch raw markdown for Terraform resources"""
    repo, docs_path = PROVIDER_REPOS[provider]
    candidates = [
        f"https://raw.githubusercontent.com/{repo}/main/{docs_path}/{resource}.html.markdown",
        f"https://raw.githubusercontent.com/{repo}/main/{docs_path}/{resource}.markdown",
        f"https://raw.githubusercontent.com/{repo}/main/docs/resources/{resource}.md",
        f"https://raw.githubusercontent.com/{repo}/main/website/docs/resources/{resource}.md",
    ]

    for url in candidates:
        try:
            r = httpx.get(url, timeout=15, follow_redirects=True)
            if r.status_code == 200 and len(r.text) > 100:
                return r.text
        except Exception:
            continue

    return None

def fetch_verified_modules(provider: str, limit: int = 30) -> list[dict]:
    """fetch verified modules from the Terraform Registry"""
    url = (
        f"https://registry.terraform.io/v1/modules"
        f"?provider={provider}&verified=true&limit={limit}"
    )
    try:
        r = httpx.get(url, timeout=15)
        return r.json().get("modules", [])
    except Exception:
        return []


def fetch_module_inputs(namespace: str, name: str, provider: str,
                        version: str = "") -> tuple[list[dict], list[dict]]:
    """Fetch a verified module's INPUT schema from the Registry detail API.

    The module list endpoint gives only name/description — without the input
    schema the LLM cannot write a complete `module {}` block.  The detail
    endpoint returns `root.inputs`, each `{name, type, default, required}`;
    a registry input is REQUIRED exactly when it has no `default`.

    Returns (required_inputs, optional_inputs) — each item {name, type}.
    """
    base = f"https://registry.terraform.io/v1/modules/{namespace}/{name}/{provider}"
    url = f"{base}/{version}" if version else base
    try:
        r = httpx.get(url, timeout=20, follow_redirects=True)
        if r.status_code != 200:
            return [], []
        root = (r.json() or {}).get("root", {}) or {}
        required, optional = [], []
        for inp in (root.get("inputs") or []):
            nm = inp.get("name", "")
            if not nm:
                continue
            is_req = inp.get("required", "default" not in inp)
            entry = {"name": nm, "type": str(inp.get("type") or "string")[:60]}
            (required if is_req else optional).append(entry)
        return required, optional
    except Exception:
        return [], []
    
def parse_resource_doc(provider: str, resource: str, markdown: str) -> dict:
    resource_id = f"{provider}_{resource}"
    #Extract resource description
    lines = markdown.splitlines()
    in_frontmatter = False
    content_start = 0
    for i, line in enumerate(lines):
        if line.strip() == "---":
            if not in_frontmatter:
                in_frontmatter = True
            else:
                content_start = i + 1
                break
    content_lines = lines[content_start:]
    clean_content = "\n".join(content_lines)

    description = ""
    for line in content_lines:
        line = line.strip()
        if (line 
            and not line.startswith("#") 
            and not line.startswith("---") 
            and not line.startswith("*")
            and not line.startswith("|")
            and not line.startswith("->")
            and len(line) > 40):
            description = line
            break
    
    #Extract HCL example blocks
    named_examples = extract_named_examples(clean_content)
    all_examples    = "\n".join(e["code"] for e in named_examples)
    
    required_args = []
    optional_args = []
    arg_section = re.search(
        r"## Argument Reference(.*?)(?=\n## |\Z)",
        clean_content,
        re.DOTALL
    )
    # Phrases that demote a docs-"Required" arg to Optional at the schema
    # level. Terraform providers use "at least one of" / "conflicts_with"
    # / "Required if" to express either-or relationships — the doc tags
    # each candidate (Required) individually but the schema only requires
    # ONE of them. Treating all as Required causes the LLM to write
    # mutually-exclusive args together, which fails validate.
    AT_LEAST_ONE_OF = (
        "at least one of",
        "exactly one of",
        "one of `",
        "conflicts with",
        "required if",
        "required unless",
        "required when",
        "mutually exclusive",
    )
    if arg_section:
        top_level = arg_section.group(1).split("###")[0]
        for line in top_level.splitlines():
            stripped = line.strip()
            req = re.match(r"^\* `(\w+)` - \(Required\)", stripped)
            if req:
                if any(p in stripped.lower() for p in AT_LEAST_ONE_OF):
                    optional_args.append(req.group(1))
                else:
                    required_args.append(req.group(1))
                continue
            opt = re.match(r"^\* `(\w+)` - \(Optional\)", stripped)
            if opt:
                optional_args.append(opt.group(1))

    deps = set()
    if all_examples:
        attr_refs = re.findall(
            r"((?:aws|google|azurerm)_[a-z_]+)\.[a-z_]+\.[a-z_]+",
            all_examples
        )
        deps.update(attr_refs)
        for block in re.findall(r"depends_on\s*=\s*\[(.*?)\]", all_examples, re.DOTALL):
            refs = re.findall(r"((?:aws|google|azurerm)_[a-z_]+)\.[a-z_]+", block)
            deps.update(refs)
    deps.discard(resource_id)
    dependencies = sorted(deps)

    examples_text = format_named_examples(named_examples)

    embed_text = f"""
Resource: {resource_id}
Description: {description}
Required arguments: {','.join(required_args) if required_args else 'none'}
Optional arguments: {','.join(optional_args) if optional_args else 'none'}
Depends on: {','.join(dependencies) if dependencies else 'none'}
{
    examples_text
}""".strip()
    
    return {
        "id": f"{provider}_{resource}",
        "embed_text": embed_text,
        "metadata": {
            "provider":      provider,
            "resource":      resource_id,
            "description":   description[:500],
            "required_args": json.dumps(required_args),
            "optional_args": json.dumps(optional_args),
            "dependencies":  json.dumps(dependencies),
            "named_examples": json.dumps(named_examples, ensure_ascii=False),
            "type":          "resource",
        }
    }
def extract_named_examples(content: str) -> list[dict]:
    examples = []
    usage_section = re.search(
        r"## Example Usage(.*?)(?=\n## |\Z)",
        content,
        re.DOTALL
    )
    if not usage_section:
        hcl_blocks = re.findall(r"```(?:hcl|terraform)\n(.*?)```", content, re.DOTALL)
        for i, block in enumerate(hcl_blocks):
            examples.append({
                "title": f"Example {i+1}" if len(hcl_blocks) > 1 else "Basic Usage",
                "code": block.strip()
            })
        return examples
    usage_text = usage_section.group(1)
    chunks = re.split(r"\n(?=### )", usage_text)
    for chunk in chunks:
        chunk = chunk.strip()
        if not chunk:
            continue
        title_match = re.match(r"### (.+)", chunk)
        title = title_match.group(1).strip() if title_match else "Basic Usage"
        hcl_match = re.search(r"```(?:hcl|terraform)\n(.*?)```", chunk, re.DOTALL)
        if not hcl_match:
            continue
        examples.append({
            "title": title,
            "code": hcl_match.group(1).strip()
        })
    if not examples:
        hcl_blocks = re.findall(r"```(?:hcl|terraform)\n(.*?)```", usage_text, re.DOTALL)
        for i, block in enumerate(hcl_blocks):
            examples.append({
                "title": f"Example {i + 1}" if len(hcl_blocks) > 1 else "Basic Usage",
                "code":  block.strip(),
            })
    return examples

def format_named_examples(named_examples: list[dict]) -> str:
    if not named_examples:
        return "Examples: none"
    lines = ["Examples:"]
    for example in named_examples:
        lines.append(f"\n{example['title']}:")
        lines.append(f"```hcl\n{example['code']}\n```")

    return "\n".join(lines)

def parse_module(module: dict,
                 required_inputs: list[dict] | None = None,
                 optional_inputs: list[dict] | None = None) -> dict:
    name = module.get("name", "")
    namespace = module.get("namespace", "")
    provider = module.get("provider", "")
    description = module.get("description", "")
    version = str(module.get("version", "") or "")
    required_inputs = required_inputs or []
    optional_inputs = optional_inputs or []

    req_names = ", ".join(i["name"] for i in required_inputs) or "none"
    embed_text = f"""
Terraform module: {namespace}/{name}/{provider}
Description: {description}
Use this module for: {name.replace('-', ' ')} on {provider}
Required inputs: {req_names}
""".strip()

    return {
        "id": f"module_{namespace}_{name}_{provider}",
        "embed_text": embed_text,
        "metadata": {
            "type":            "module",
            "name":            name,
            "namespace":       namespace,
            "provider":        provider,
            "description":     description[:500],
            "source":          f"{namespace}/{name}/{provider}",
            "version":         version,
            # input schema — what makes the module actually usable by the LLM
            "required_inputs": json.dumps(required_inputs[:25], ensure_ascii=False),
            "optional_inputs": json.dumps(
                [i["name"] for i in optional_inputs[:40]], ensure_ascii=False),
        }
    }

def build_knowledge_base(providers: list[str] = ["aws", "google", "azurerm"], skip_existing: bool= True):
    embedding_fn = SentenceTransformerEmbeddingFunction(
    model_name="all-mpnet-base-v2"
    )
    client = chromadb.PersistentClient(path= VECTOR_DB_PATH)
    collection = client.get_or_create_collection(
        name = "iac_knowledge_base",
        embedding_function= embedding_fn,
        metadata= {"hnsw:space": "cosine"} 
    )

    documents = []
    metadatas = []
    ids = []
    failed = []

    for provider in providers:
        print(f"\n[{provider}] : discovering resources")
        all_resources = discover_all_resources(provider)
        print(f"[{provider}] found {len(all_resources)} resources")
        time.sleep(0.5)

        for i, resource in enumerate(all_resources, 1):
            resource_id = f"{provider}_{resource}"
            print(f"  [{i}/{len(all_resources)}] {resource_id}", end=" ")

            markdown = fetch_resource_doc(provider, resource)
            if not markdown:
                print("Markdown file not found")
                failed.append(resource_id)
                continue
            try:
                parsed = parse_resource_doc(provider, resource, markdown)
                documents.append(parsed["embed_text"])
                metadatas.append(parsed["metadata"])
                ids.append(parsed["id"])
            except Exception as e:
                print(f"Parsing Error : {e}")
                failed.append(resource_id)
            time.sleep(0.3)
    print("\n[Modules] fetching verified modules")
    for provider in providers:
        modules = fetch_verified_modules(provider, limit=100)
        for j, module in enumerate(modules, 1):
            # Fetch the input schema so the module is actually usable by the
            # LLM (it needs the required-input list to write a complete block).
            req, opt = fetch_module_inputs(
                module.get("namespace", ""), module.get("name", ""),
                module.get("provider", ""), str(module.get("version", "") or ""),
            )
            parsed = parse_module(module, req, opt)
            documents.append(parsed["embed_text"])
            metadatas.append(parsed["metadata"])
            ids.append(parsed["id"])
            print(f"  [{j}/{len(modules)}] {parsed['metadata']['source']} "
                  f"({len(req)} required inputs)")
            time.sleep(0.25)
        print(f"{len(modules)} modules found for {provider}")

    print(f"\n Embedding and storing {len(documents)} documents")

    batch_size = 50
    for i in range(0, len(documents), batch_size):
        collection.upsert(
            ids=ids[i:i+batch_size],
            documents=documents[i:i+batch_size],
            metadatas=metadatas[i:i+batch_size],
        )
        print(f"Stored batch {i//batch_size + 1}/{(len(documents)-1)//batch_size + 1}")

    print(f"\nDone. Knowledge base : {collection.count()} documents")
    
    if failed:
        print(f"\nFailed ({len(failed)}):")
        for f in failed:
            print(f"  - {f}")

if __name__ == "__main__":
    build_knowledge_base()