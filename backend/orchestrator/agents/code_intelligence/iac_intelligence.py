"""Top-level orchestrator for Module A (dependency-based) + Module B
(declarative-IaC readers) + existing-IaC detector.

Single entry point so `agent.py` only needs one call.  Returns a bundle
that the synthesizer drops onto the architecture report.

Responsibilities:
  * Pre-fetch the small set of declaration files used by the readers
    (so each reader stays a sync pure function over a file_provider).
  * Discover amplify/functions/<name>/ directories (needs file listing,
    can't be done by a sync file_provider).
  * Run Module A (dependency resolver) against the aggregated deps map.
  * Run each Module B reader.
  * Run the existing-IaC detector against the repo file index.
  * Convert Module B `DeclaredResource`s to `ScanHit`s and return them
    alongside Module A hits, so the caller can feed both into the
    existing `cloud_sdk_resolver.resolve()` for unified dedup.
"""
from __future__ import annotations
import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

from backend.shared.schemas.pipeline_state import ServiceInfo

logger = logging.getLogger(__name__)


# ── Bundle returned to the synthesizer ──────────────────────────────────────

@dataclass
class IacIntelligenceBundle:
    """Output of the IaC intelligence run.

    `extra_hits` are appended to whatever the call-site scanner produced
    before `cloud_sdk_resolver.resolve()` runs.  `extra_properties`
    feeds the per-resource `properties` merge that runs AFTER resolve()
    (because resolve dedups on `_dedup_key`, not on properties)."""
    extra_hits:        list = field(default_factory=list)        # list[ScanHit]
    extra_properties:  dict = field(default_factory=dict)        # (kind, provider, name) → properties
    has_existing_iac:  bool = False
    existing_iac_systems: list[str] = field(default_factory=list)
    existing_iac_paths:   list[str] = field(default_factory=list)
    # Per-reader counts for logging — keeps the agent's INFO line stable.
    counts:           dict[str, int] = field(default_factory=dict)


# ── File paths we probe (sync file_provider input) ──────────────────────────

_AMPLIFY_PATHS = (
    "amplify/backend.ts", "amplify/backend.js",
    "amplify/backend.mts", "amplify/backend.mjs",
    "amplify/auth/resource.ts", "amplify/auth/resource.js",
    "amplify/data/resource.ts", "amplify/data/resource.js",
    "amplify/storage/resource.ts", "amplify/storage/resource.js",
)
_SERVERLESS_PATHS = (
    "serverless.yml", "serverless.yaml",
    "serverless.ts", "serverless.js",
)
_SAM_PATHS = (
    "template.yaml", "template.yml",
    "sam-template.yaml", "sam-template.yml",
    "samconfig.yaml",
)
_FIREBASE_PATHS = (
    "firebase.json", ".firebaserc",
    "firestore.rules", "firestore.indexes.json",
    "storage.rules", "database.rules.json",
    "remoteconfig.template.json",
    "functions/index.js", "functions/index.ts",
    "functions/src/index.js", "functions/src/index.ts",
)


def _all_probe_paths() -> list[str]:
    return list(_AMPLIFY_PATHS + _SERVERLESS_PATHS + _SAM_PATHS + _FIREBASE_PATHS)


# Patterns we feed `vcs.find_files` to discover existing IaC for the gate.
# Globs are intentionally broad — the detector's predicates do the precise
# is-this-real-IaC filtering.
_IAC_GLOBS = (
    "*.tf", "*.tf.json", "*.tfvars",
    "*.bicep", "*.bicepparam",
    "cdk.json", "cdktf.json",
    "Pulumi.yaml", "Pulumi.yml",
    "Pulumi.dev.yaml", "Pulumi.prod.yaml",
    "azuredeploy.json", "mainTemplate.json", "createUiDefinition.json",
    "cfn.yaml", "cfn.yml", "cloudformation.yaml", "cloudformation.yml",
)


async def _fetch_text(vcs, repo_url: str, path: str) -> tuple[str, str]:
    """Best-effort `(path, content)` fetch.  Returns content="" on any
    error — the readers tolerate empty strings as "file not present"."""
    try:
        content = await asyncio.wait_for(vcs.read_file(repo_url, path), timeout=10)
        return path, content or ""
    except Exception:
        return path, ""


async def _discover_amplify_function_dirs(vcs, repo_url: str) -> tuple[str, ...]:
    """Return basenames of `amplify/functions/<name>/` directories.

    `vcs.list_files` is the cheap path; falls back to find_files for
    adapters that don't expose listing."""
    try:
        listing = await asyncio.wait_for(
            vcs.list_files(repo_url, "amplify/functions"), timeout=10,
        )
    except Exception:
        listing = []
    if not isinstance(listing, list):
        return ()
    # Listing items can be strings (paths) or dicts ({name, type}); we
    # only want the immediate subdirectory names.
    names: list[str] = []
    for item in listing:
        name = ""
        if isinstance(item, str):
            # path form: "amplify/functions/<name>" or "<name>"
            tail = item.rstrip("/").split("/")[-1]
            name = tail
        elif isinstance(item, dict):
            t = item.get("type") or item.get("kind") or ""
            if t and str(t).lower() not in ("dir", "directory", "tree"):
                continue
            name = str(item.get("name") or item.get("path") or "").rstrip("/").split("/")[-1]
        if name and name != "functions":
            names.append(name)
    # Stable + deduplicated.
    return tuple(sorted(set(names)))


async def _enumerate_iac_files(vcs, repo_url: str) -> list[str]:
    """Return a flat list of repo-relative paths that match any IaC glob."""
    found: list[str] = []
    seen: set[str] = set()
    for pat in _IAC_GLOBS:
        try:
            matches = await asyncio.wait_for(
                vcs.find_files(repo_url, pat), timeout=10,
            )
        except Exception:
            continue
        if not isinstance(matches, list):
            continue
        for m in matches:
            if isinstance(m, str) and m and m not in seen:
                seen.add(m)
                found.append(m)
    return found


# ── Orchestrator ─────────────────────────────────────────────────────────────

async def run(
    vcs,
    repo_url: str,
    dependencies: dict[str, Any] | None = None,   # accepted for back-compat; unused
    services: "list[ServiceInfo] | None" = None,  # accepted for back-compat; unused
) -> IacIntelligenceBundle:
    """Run the async IaC-intelligence pre-pass: Module B (declarative
    readers) + the existing-IaC detector.  Module A (dependency-based
    detection) runs separately inside `_assemble_report` against the
    authoritative aggregated dependency map — see the note below.

    Crash-resilient: any one failure degrades that section, never the
    whole pipeline.  Always returns a bundle (possibly empty).

    `dependencies` / `services` are accepted but unused — kept so older
    callers don't break; remove once all call sites pass nothing."""
    bundle = IacIntelligenceBundle()

    # ── Concurrent file pre-fetch + amplify-dir discovery + IaC glob ─
    fetch_paths = _all_probe_paths()
    fetch_tasks = [_fetch_text(vcs, repo_url, p) for p in fetch_paths]
    try:
        results = await asyncio.gather(
            *fetch_tasks,
            _discover_amplify_function_dirs(vcs, repo_url),
            _enumerate_iac_files(vcs, repo_url),
            return_exceptions=True,
        )
    except Exception as e:
        logger.warning("[iac_intelligence] prefetch failed: %r", e)
        return bundle

    file_pairs = [r for r in results[:-2] if isinstance(r, tuple)]
    fn_dirs = results[-2] if isinstance(results[-2], tuple) else ()
    iac_files = results[-1] if isinstance(results[-1], list) else []
    file_map: dict[str, str] = {p: c for p, c in file_pairs if c}

    def file_provider(path: str) -> str | None:
        return file_map.get(path) or None

    # NOTE: Module A (dependency-based hits) intentionally runs OUTSIDE
    # this function — inside `_assemble_report`'s cloud_sdk_resolver
    # block — because the authoritative aggregated `dependencies` map
    # (lockfile-resolved, richer than per-service parsed deps) is only
    # built there.  Running it here against the sparser pre-pass deps
    # would under-detect.  This function owns the ASYNC-only work
    # (file fetches for Module B readers + the existing-IaC file glob).

    # ── Module B: declarative readers ───────────────────────────────
    declared_all: list = []
    for label, runner in _readers(fn_dirs):
        try:
            declared = runner(file_provider)
            if declared:
                declared_all.extend(declared)
                bundle.counts[label] = len(declared)
        except Exception as e:
            logger.warning("[iac_intelligence] reader %s failed: %r", label, e)

    # ── Scan AppSync custom-resolver entry files for what they reach ──
    # An Amplify custom resolver (`a.handler.custom({ entry, dataSource })`)
    # is AppSync JS resolver code whose backing resource isn't in the
    # dependency manifest — e.g. an HTTP data source to Bedrock that the
    # resolver hits via `resourcePath: "/model/.../invoke"`.  Fetch each
    # entry file and run the call-site catalog over it (which now matches
    # both real SDK calls AND the AppSync HTTP-resolver Bedrock shape);
    # emit a DeclaredResource per hit, attributed to the AppSync API.
    # This is what recovers bedrock_model for the AppSync→Bedrock pattern.
    try:
        resolver_entries: list[str] = []
        for r in declared_all:
            props = getattr(r, "properties", None)
            if not isinstance(props, dict):
                continue
            raw = props.get("resolver_entries") or ""
            for ep in str(raw).split(","):
                ep = ep.strip()
                if ep and ep not in resolver_entries:
                    resolver_entries.append(ep)
        if resolver_entries:
            from backend.orchestrator.agents.code_intelligence.iam_catalog import scan
            from backend.orchestrator.agents.code_intelligence.declarative_iac_common import (
                DeclaredResource as _DR,
            )
            scanned = 0
            for entry_path in resolver_entries:
                _, content = await _fetch_text(vcs, repo_url, entry_path)
                if not content:
                    continue
                scanned += 1
                seen_kinds: set[tuple[str, str]] = set()
                for hit in scan(content, service_name="", file=entry_path):
                    key = (hit.kind, hit.provider)
                    if key in seen_kinds:
                        continue
                    seen_kinds.add(key)
                    declared_all.append(_DR(
                        kind=hit.kind, provider=hit.provider,
                        resource_name=hit.resource_name,
                        iam_actions=tuple(hit.iam_actions),
                        file=entry_path, line=hit.line, snippet=hit.snippet,
                        sdk_label=hit.sdk_label,
                        properties={"reached_by": "appsync_resolver"},
                    ))
            if scanned:
                bundle.counts["resolver_scan"] = scanned
    except Exception as e:
        logger.warning("[iac_intelligence] resolver-entry scan failed: %r", e)

    if declared_all:
        try:
            from backend.orchestrator.agents.code_intelligence.cloud_sdk_resolver import (
                declared_resources_to_hits, declared_properties_by_key,
            )
            bundle.extra_hits.extend(declared_resources_to_hits(declared_all))
            bundle.extra_properties = declared_properties_by_key(declared_all)
        except Exception as e:
            logger.warning("[iac_intelligence] fusion failed: %r", e)

    # ── Existing-IaC detector (gate) ────────────────────────────────
    try:
        from backend.orchestrator.agents.code_intelligence.existing_iac_detector import (
            detect, summarise,
        )
        detections = detect(iac_files)
        if detections:
            systems, paths = summarise(detections)
            bundle.has_existing_iac = True
            bundle.existing_iac_systems = systems
            bundle.existing_iac_paths = paths
            bundle.counts["existing_iac"] = len(detections)
    except Exception as e:
        logger.warning("[iac_intelligence] detector failed: %r", e)

    return bundle


def _readers(fn_dirs: tuple[str, ...]):
    """Return [(label, reader_callable), ...].  Defined here so we can
    inject the amplify function dirs without leaking detail to run()."""
    from backend.orchestrator.agents.code_intelligence import (
        amplify_reader, serverless_reader, sam_reader, firebase_reader,
    )
    return [
        ("amplify",    lambda fp: amplify_reader.read(fp, extra_function_dirs=fn_dirs)),
        ("serverless", serverless_reader.read),
        ("sam",        sam_reader.read),
        ("firebase",   firebase_reader.read),
    ]
