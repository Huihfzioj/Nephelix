"""Module B reader — Firebase application config.

Firebase is GCP's app-framework counterpart to AWS Amplify Gen 2.  A
repo using Firebase has:

    firebase.json                # service enablement + routing
    .firebaserc                  # project id pin
    functions/                   # Cloud Functions source
    firestore.rules              # implies Firestore
    firestore.indexes.json
    storage.rules                # implies Cloud Storage
    database.rules.json          # implies Realtime Database

`firebase.json` declares which products the app uses via its top-level
keys.  Each key implies a specific GCP/Firebase resource:

    "hosting"   → cloud_run_service or cloud_function (for SSR) +
                  cdn (Firebase Hosting CDN)
    "functions" → cloud_function (one per exported handler — we can't
                  enumerate without parsing the source, so we emit a
                  single placeholder; the dependency_cloud_resolver
                  picks up `firebase-functions` separately)
    "firestore" → firestore_database
    "storage"   → gcs_bucket
    "database"  → kv_cache (Realtime DB — closest neutral kind)
    "remoteconfig" → app_configuration (closest neutral kind)
    "auth"      → identity_provider (Firebase Auth — GCP-managed)

We deliberately keep this shallow.  Firebase apps usually rely on
generated infra (no Terraform), so detection + IAM seeding is the
primary value.  Resource *names* are usually project-derived (the
Firestore database is "(default)" per project), so we leave names empty
and let the iac_generator label them by project.
"""
from __future__ import annotations
import json
import re

from backend.orchestrator.agents.code_intelligence.declarative_iac_common import (
    DeclaredResource, FileProvider,
)


_CONFIG_FILE = "firebase.json"
_PROJECT_FILE = ".firebaserc"


def detect(file_provider: FileProvider) -> bool:
    """Firebase-positive when firebase.json exists OR the legacy
    .firebaserc is present (some older repos drop firebase.json)."""
    return bool(file_provider(_CONFIG_FILE) or file_provider(_PROJECT_FILE))


# Map firebase.json top-level keys → (kind, provider, iam_actions, sdk_label).
# `cdn` is a neutral kind because Firebase Hosting CDN doesn't have a
# direct Terraform resource — it's enabled implicitly by hosting config.
_KEY_TO_RESOURCE: dict[str, tuple[str, str, tuple[str, ...], str]] = {
    "hosting":      ("cdn",                  "gcp",  (),                                                        "firebase.hosting"),
    "functions":    ("cloud_function",       "gcp",  ("cloudfunctions.functions.invoke",),                       "firebase.functions"),
    "firestore":    ("firestore_database",   "gcp",  ("datastore.entities.get", "datastore.entities.create",
                                                       "datastore.entities.update", "datastore.entities.delete"), "firebase.firestore"),
    "storage":      ("gcs_bucket",           "gcp",  ("storage.objects.get", "storage.objects.create",
                                                       "storage.objects.delete", "storage.objects.list"),       "firebase.storage"),
    "database":     ("kv_cache",             "gcp",  (),                                                        "firebase.database"),
    "remoteconfig": ("app_configuration",    "gcp",  (),                                                        "firebase.remoteconfig"),
    # Firebase Auth lives under `auth` only in some configs; in others
    # it's implicit.  We register it when explicitly listed.
    "auth":         ("identity_provider",    "firebase",  (),                                                   "firebase.auth"),
}


def _project_id(file_provider: FileProvider) -> str:
    """Extract `projects.default` from .firebaserc, or "" if absent."""
    raw = file_provider(_PROJECT_FILE)
    if not raw:
        return ""
    try:
        doc = json.loads(raw)
    except Exception:
        return ""
    if not isinstance(doc, dict):
        return ""
    projects = doc.get("projects")
    if isinstance(projects, dict):
        default = projects.get("default")
        if isinstance(default, str) and default:
            return default
    return ""


# When firebase.json itself is missing but companion files exist, the
# product is still in use — surface a minimal hit so IAM seeds correctly.
_COMPANION_HINTS: tuple[tuple[str, str], ...] = (
    ("firestore.rules",      "firestore"),
    ("firestore.indexes.json","firestore"),
    ("storage.rules",        "storage"),
    ("database.rules.json",  "database"),
    ("remoteconfig.template.json", "remoteconfig"),
)


def read(file_provider: FileProvider) -> list[DeclaredResource]:
    if not detect(file_provider):
        return []
    project = _project_id(file_provider)
    raw_cfg = file_provider(_CONFIG_FILE) or "{}"
    try:
        cfg = json.loads(raw_cfg)
        if not isinstance(cfg, dict):
            cfg = {}
    except Exception:
        cfg = {}
    used_keys: set[str] = set()
    # Top-level keys in firebase.json — each maps to a product.
    for k in cfg.keys():
        if isinstance(k, str):
            used_keys.add(k)
    # Companion-file fallback — fills gaps in slim firebase.json files.
    for companion, key in _COMPANION_HINTS:
        if file_provider(companion):
            used_keys.add(key)
    out: list[DeclaredResource] = []
    for key in sorted(used_keys):
        spec = _KEY_TO_RESOURCE.get(key)
        if not spec:
            continue
        kind, provider, iam, label = spec
        props: dict = {}
        if project:
            props["project_id"] = project
        # For hosting, hint at SSR mode if `frameworksBackend` is set —
        # this signals cloud_function or cloud_run as the SSR runtime.
        if key == "hosting" and isinstance(cfg.get("hosting"), (dict, list)):
            hosting_entry = cfg["hosting"]
            if isinstance(hosting_entry, list) and hosting_entry:
                hosting_entry = hosting_entry[0]
            if isinstance(hosting_entry, dict):
                fb = hosting_entry.get("frameworksBackend")
                if isinstance(fb, dict):
                    region = fb.get("region")
                    if isinstance(region, str):
                        props["region"] = region
                    props["ssr"] = "true"
        out.append(DeclaredResource(
            kind=kind, provider=provider,
            resource_name=project or "",   # Firebase derives most names from project
            iam_actions=iam,
            file=_CONFIG_FILE,
            snippet=f"firebase.json[{key!r}]",
            sdk_label=label,
            properties=props,
        ))
    return out


# ── Cloud-Functions handler enumeration (best-effort) ────────────────────────
# A repo with functions/ usually exports many handlers from functions/index.js
# (or src/index.ts).  We can't get exact handler counts without running the
# source, but a quick regex over `exports.<name>` / `export const <name>` /
# `export async function <name>` gives a useful hint.  Returns a list of
# detected handler names — caller may either log them or emit additional
# cloud_function resources keyed by handler name.

_EXPORT_PATTERNS = (
    re.compile(r"""\bexports\.([A-Za-z_][\w]*)\s*="""),
    re.compile(r"""\bexport\s+const\s+([A-Za-z_][\w]*)\s*="""),
    re.compile(r"""\bexport\s+async\s+function\s+([A-Za-z_][\w]*)\s*\("""),
    re.compile(r"""\bexport\s+function\s+([A-Za-z_][\w]*)\s*\("""),
)


def discover_function_handlers(file_provider: FileProvider) -> list[str]:
    """Probe the conventional functions entry points for exported
    handlers.  Best-effort and idempotent — duplicates are deduped."""
    out: list[str] = []
    seen: set[str] = set()
    for entry in ("functions/index.js", "functions/index.ts",
                  "functions/src/index.js", "functions/src/index.ts"):
        content = file_provider(entry)
        if not content:
            continue
        for pat in _EXPORT_PATTERNS:
            for m in pat.finditer(content):
                name = m.group(1)
                if name in seen:
                    continue
                seen.add(name)
                out.append(name)
    return out
