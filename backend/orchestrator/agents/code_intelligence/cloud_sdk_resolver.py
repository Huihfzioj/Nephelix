"""Phase 2 / Track A — Cloud SDK Resolver.

Turns the raw output of `iam_catalog.scan()` into the schema-shaped
slots that the architecture_proposer and iac_generator consume:

  * `ArchitectureReport.required_cloud_resources` — one
    `CloudResourceRef` per distinct (kind, name) the application uses.
  * `ServiceInfo.iam_actions` — the union of IAM actions implied by
    every cloud SDK call inside that service's source.

The resolver is deliberately a pure function so it is testable without
the agent / sandbox / VCS adapter.  Source acquisition is the caller's
responsibility (the code_intelligence agent already does a single
repo-wide `grep_repo` and feeds the results in).

Deduplication strategy
----------------------
Two call sites refer to the SAME resource when both:
  * they share `kind` and `provider`
  * AND one of:
      - both have non-empty `resource_name` and they match, OR
      - both have non-empty `env_var_ref` and they match, OR
      - exactly one has a literal name and the other an env var ref,
        and the env var name and the literal cannot be reconciled —
        treated as DIFFERENT (operator review preferred over silent
        merge that would conflate two real buckets).

When a resource is detected only through an env-var reference, the
final `CloudResourceRef.name` is left empty and the env-var name is
stored in `properties["env_var"]` so the iac_generator can wire the
generated resource's name back into the service's environment.
"""
from __future__ import annotations
from dataclasses import dataclass, field
from typing import Callable, Iterable

from backend.orchestrator.agents.code_intelligence.iam_catalog import (
    ScanHit, scan,
)
from backend.shared.schemas.pipeline_state import (
    CloudResourceRef, CodeReference, ServiceInfo, _ALLOWED_RESOURCE_KINDS,
)


# ── Result container ─────────────────────────────────────────────────────────

@dataclass
class ResolvedCloudResources:
    """Output of the resolver — drop directly into the ArchitectureReport
    and onto each ServiceInfo."""
    resources: list[CloudResourceRef] = field(default_factory=list)
    # service_name → sorted list of IAM actions (stable for downstream diffs).
    iam_by_service: dict[str, list[str]] = field(default_factory=dict)
    # service_name → resource_name(s) referenced by this service — for
    # logging / operator review.
    resources_by_service: dict[str, list[str]] = field(default_factory=dict)


# ── Aggregation ──────────────────────────────────────────────────────────────

def _dedup_key(hit: ScanHit) -> tuple[str, str, str, str]:
    """Stable identity for "is this the same resource?"

    Tuple shape: (kind, provider, name_or_env_marker, scope_hint).
    `scope_hint` is empty when we have a real identifier and non-empty
    when we don't, to keep otherwise-equal "anonymous" hits from
    collapsing onto one resource.
    """
    if hit.resource_name:
        return (hit.kind, hit.provider, hit.resource_name, "")
    if hit.env_var_ref:
        return (hit.kind, hit.provider, f"env:{hit.env_var_ref}", "")
    # Anonymous hit — bucket by file so two unrelated anonymous call sites
    # don't get conflated.  The architecture_proposer / operator can later
    # merge them if appropriate.
    return (hit.kind, hit.provider, "", hit.file)


def resolve(hits: Iterable[ScanHit],
            hit_to_service: Callable[[ScanHit], str]) -> ResolvedCloudResources:
    """Aggregate ScanHits into CloudResourceRef entries + per-service IAM.

    `hit_to_service(hit) → service_name` maps a file (via the hit's
    `.file` field) to the owning service.  The agent supplies a longest-
    path-match implementation; tests supply trivial dicts.
    """
    by_key: dict[tuple, dict] = {}
    iam_by_service: dict[str, set[str]] = {}
    resources_by_service: dict[str, set[str]] = {}

    for hit in hits:
        if hit.kind not in _ALLOWED_RESOURCE_KINDS:
            # Schema vocabulary safeguard — never produce a CloudResourceRef
            # with a kind the schema rejects.  Add the kind to
            # `_ALLOWED_RESOURCE_KINDS` first, then catalog patterns.
            continue
        svc = hit_to_service(hit) or ""
        # Per-service IAM aggregation runs even when the hit is anonymous.
        if svc:
            iam_by_service.setdefault(svc, set()).update(hit.iam_actions)

        key = _dedup_key(hit)
        entry = by_key.get(key)
        if entry is None:
            entry = {
                "kind":             hit.kind,
                "provider":         hit.provider,
                "name":             hit.resource_name,
                "env_var":          hit.env_var_ref,
                "references":       [],
                "used_by_services": set(),
                "iam_actions":      set(),
                "_sdk_labels":      set(),
                "_sources":         set(),
            }
            by_key[key] = entry
        entry["_sources"].add(getattr(hit, "detection_source", "callsite") or "callsite")
        entry["iam_actions"].update(hit.iam_actions)
        entry["references"].append(CodeReference(
            service_name=svc or "(unknown)",
            file=hit.file,
            line=hit.line,
            snippet=hit.snippet,
        ))
        if svc:
            entry["used_by_services"].add(svc)
            resources_by_service.setdefault(svc, set()).add(
                hit.resource_name or (f"env:{hit.env_var_ref}" if hit.env_var_ref else f"anon@{hit.file}")
            )
        if hit.sdk_label:
            entry["_sdk_labels"].add(hit.sdk_label)
        # If we previously saw an env-only hit and now see a literal name
        # (or vice versa), promote the literal — it's more authoritative.
        if not entry["name"] and hit.resource_name:
            entry["name"] = hit.resource_name
        if not entry["env_var"] and hit.env_var_ref:
            entry["env_var"] = hit.env_var_ref

    resources: list[CloudResourceRef] = []
    # Parallel set of resource ids that came purely from call-site
    # detection — these are NOT eligible for the anonymous-merge below
    # (two un-named call-site resources in different files may be
    # genuinely distinct).  Dependency/declarative anonymous resources
    # ARE eligible (they denote a singular service-kind the app uses).
    _callsite_only_ids: set[int] = set()
    for entry in by_key.values():
        properties: dict[str, str] = {"provider": entry["provider"]}
        if entry["env_var"]:
            properties["env_var"] = entry["env_var"]
        if entry["_sdk_labels"]:
            properties["sdk"] = ",".join(sorted(entry["_sdk_labels"]))
        _r = CloudResourceRef(
            kind=entry["kind"],
            name=entry["name"],
            references=entry["references"],
            used_by_services=sorted(entry["used_by_services"]),
            iam_actions=sorted(entry["iam_actions"]),
            properties=properties,
        )
        if entry.get("_sources", set()) <= {"callsite"}:
            _callsite_only_ids.add(id(_r))
        resources.append(_r)

    # ── Consolidate anonymous resources by (kind, provider) ──────────
    # `_dedup_key` buckets name-less, env-less hits BY FILE so two
    # unrelated anonymous call sites don't conflate.  But when the same
    # conceptual resource is detected by multiple sources — e.g. a
    # declarative reader (file=amplify/data/resource.ts) AND a
    # dependency hit (file=package.json) both yield an anonymous
    # `appsync_api/aws` — that file-bucketing leaves duplicates the app
    # doesn't actually have (there's one AppSync API, not two).  A hit
    # with NO name AND NO env-var is fundamentally un-instanceable: you
    # cannot tell two of them apart, so collapsing them to a single
    # "this kind of resource is used by services X, Y" entry is both
    # safe and what the operator expects.  Resources WITH a name or an
    # env-var are untouched (those ARE distinguishable instances).
    _anon_groups: dict[tuple[str, str], list[CloudResourceRef]] = {}
    _kept: list[CloudResourceRef] = []
    for r in resources:
        is_anon = (not r.name) and (not r.properties.get("env_var"))
        # Only declarative/dependency anonymous resources are merge-
        # eligible.  Pure call-site anonymous resources pass through
        # untouched (preserves "different files → distinct resources").
        if is_anon and id(r) not in _callsite_only_ids:
            _anon_groups.setdefault((r.kind, r.properties.get("provider", "")), []).append(r)
        else:
            _kept.append(r)
    for (_kind, _prov), group in _anon_groups.items():
        if len(group) == 1:
            _kept.append(group[0])
            continue
        # Merge the group into one resource.
        merged_refs: list = []
        merged_used: set[str] = set()
        merged_iam: set[str] = set()
        merged_sdk: set[str] = set()
        merged_props: dict[str, str] = {"provider": _prov}
        for g in group:
            merged_refs.extend(g.references)
            merged_used.update(g.used_by_services)
            merged_iam.update(g.iam_actions)
            for _lbl in (g.properties.get("sdk", "") or "").split(","):
                if _lbl:
                    merged_sdk.add(_lbl)
            # Preserve any reader-supplied scalar props (region, sku, …)
            # except the bookkeeping keys we recompute.
            for _k, _v in g.properties.items():
                if _k not in ("provider", "sdk", "env_var"):
                    merged_props.setdefault(_k, _v)
        if merged_sdk:
            merged_props["sdk"] = ",".join(sorted(merged_sdk))
        _kept.append(CloudResourceRef(
            kind=_kind,
            name="",
            references=merged_refs,
            used_by_services=sorted(merged_used),
            iam_actions=sorted(merged_iam),
            properties=merged_props,
        ))
    resources = _kept

    # Stable ordering — same input → same output.  Kind first, then
    # name (or env-var fallback), so diff-friendly when the report is
    # serialised to disk.
    resources.sort(key=lambda r: (r.kind, r.name or r.properties.get("env_var", ""),
                                   ",".join(r.used_by_services)))

    return ResolvedCloudResources(
        resources=resources,
        iam_by_service={s: sorted(a) for s, a in iam_by_service.items()},
        resources_by_service={s: sorted(r) for s, r in resources_by_service.items()},
    )


# ── File-path → service-name mapping helper ──────────────────────────────────

def make_file_to_service(services: list[ServiceInfo]) -> Callable[[ScanHit], str]:
    """Return a longest-prefix-match resolver for hit.file → service name.

    Services with empty / "." paths are treated as the fallback for any
    file not matched by a more specific service path — this handles
    monorepos with a single root-level service.
    """
    # Normalise once; build a list sorted longest-prefix first.
    norm: list[tuple[str, str]] = []
    fallback = ""
    for s in services:
        path = (s.path or "").replace("\\", "/").strip("/")
        if not path or path == ".":
            fallback = fallback or s.name
            continue
        norm.append((path + "/", s.name))
    norm.sort(key=lambda t: len(t[0]), reverse=True)

    def _resolve(hit: ScanHit) -> str:
        fp = hit.file.replace("\\", "/").lstrip("/")
        for prefix, name in norm:
            if fp.startswith(prefix):
                return name
        return fallback

    return _resolve


# ── Compound regex for "grep everything in one pass" ─────────────────────────
# The agent uses this to do a SINGLE repo-wide grep instead of one per SDK
# pattern.  Matching lines are then re-scanned via `iam_catalog.scan()`
# which applies the precise per-pattern logic and produces ScanHits.

def build_grep_megapattern() -> str:
    """Return one ERE that matches any line containing any cataloged SDK
    call shape.  Used as the input to `vcs.grep_repo(pattern)`.

    The pattern is intentionally coarse — it errs on the side of recall;
    the per-pattern `scan()` pass throws out false positives.
    """
    # A short hand-curated trigger set covers every catalog family with
    # very low false-positive rate.  Maintained alongside SDK_PATTERNS;
    # tests below guard against drift.
    triggers = [
        # boto3 / AWS
        r"\.put_object\(", r"\.get_object\(", r"\.upload_file",
        r"\.download_file", r"\.list_objects", r"\.delete_object\(",
        r"\.generate_presigned_url\(",
        r"\.send_message\(", r"\.receive_message\(", r"\.send_message_batch\(",
        r"\.publish\(", r"\.subscribe\(",
        r"\.put_item\(", r"\.get_item\(", r"\.update_item\(",
        r"\.query\(", r"\.scan\(",
        r"boto3\.resource\(", r"boto3\.client\(",
        r"\.get_secret_value\(", r"\.create_secret\(",
        r"\.get_parameter\(", r"\.get_parameters\(", r"\.put_parameter\(",
        r"\.encrypt\(", r"\.decrypt\(", r"\.generate_data_key\(",
        r"\.send_email\(", r"\.send_raw_email\(", r"\.verify_email_identity\(",
        r"\.put_events\(", r"\.put_rule\(",
        # @aws-sdk JS/TS
        r"new\s+PutObjectCommand", r"new\s+GetObjectCommand",
        r"new\s+DeleteObjectCommand", r"new\s+ListObjectsV2Command",
        r"new\s+SendMessageCommand", r"new\s+ReceiveMessageCommand",
        r"new\s+PublishCommand", r"new\s+GetSecretValueCommand",
        r"new\s+(GetItemCommand|PutItemCommand|QueryCommand|ScanCommand)",
        r"new\s+SendEmailCommand", r"new\s+PutEventsCommand",
        # Azure
        r"get_container_client\(", r"getContainerClient\(",
        r"upload_blob\(", r"download_blob\(",
        r"get_queue_sender\(", r"get_queue_receiver\(",
        r"get_topic_sender\(",
        r"EventGridPublisherClient\(",
        r"\.get_secret\(", r"\.set_secret\(",
        r"\.upsert_item\(", r"\.read_item\(", r"\.query_items\(",
        # GCP
        r"storage\.Client\(\)", r"storage\.Bucket\(", r"new\s+Storage\(",
        r"PublisherClient", r"SubscriberClient",
        r"\.access_secret_version\(",
        r"projects/[^/]+/secrets/",
        r"firestore\.Client\(\)",
    ]
    return "(" + "|".join(triggers) + ")"


# ── Grep-output → ScanHit adapter ────────────────────────────────────────────

# ── Module B fusion ──────────────────────────────────────────────────────────
# `DeclaredResource` from the declarative-IaC readers carries the same
# logical fields as `ScanHit` plus a `properties` bag we drop into the
# eventual `CloudResourceRef.properties`.  Converting up-front lets the
# existing `resolve()` dedup+aggregation handle the entire pipeline in
# one pass: Module A (manifest deps) + Module B (Amplify/SAM/Serverless/
# Firebase) + call-site scanner all flow through identical machinery.

def declared_resources_to_hits(declared: Iterable) -> list[ScanHit]:
    """Adapter — DeclaredResource → ScanHit.

    Accepts anything with the fields we need (duck-typed) so this module
    doesn't import from `declarative_iac_common` (keeps the dependency
    arrow pointing only one way: callers import THIS module to fuse).
    """
    out: list[ScanHit] = []
    for d in declared:
        kind = getattr(d, "kind", "")
        if not kind:
            continue
        out.append(ScanHit(
            kind=kind,
            provider=getattr(d, "provider", "") or "",
            iam_actions=tuple(getattr(d, "iam_actions", ()) or ()),
            resource_name=getattr(d, "resource_name", "") or "",
            env_var_ref=getattr(d, "env_var_ref", "") or "",
            file=getattr(d, "file", "") or "",
            line=int(getattr(d, "line", 0) or 0),
            snippet=getattr(d, "snippet", "") or "",
            sdk_label=getattr(d, "sdk_label", "") or "",
            detection_source="declarative",
        ))
    return out


def declared_properties_by_key(declared: Iterable) -> dict[tuple[str, str, str], dict]:
    """Index DeclaredResource.properties by (kind, provider, resource_name)
    so the caller can merge them onto `CloudResourceRef.properties` after
    `resolve()` runs.  Keeps `resolve()` itself oblivious to the props
    bag (which is reader-shaped and may carry arbitrary scalar config).
    """
    out: dict[tuple[str, str, str], dict] = {}
    for d in declared:
        kind = getattr(d, "kind", "")
        if not kind:
            continue
        props = getattr(d, "properties", None) or {}
        if not isinstance(props, dict) or not props:
            continue
        key = (kind, getattr(d, "provider", "") or "", getattr(d, "resource_name", "") or "")
        # Last-write-wins by reader order (Module B readers are called
        # sequentially; if Amplify and SAM both declared the same name
        # the later one supplements the earlier).
        existing = out.get(key) or {}
        existing.update({str(k): str(v) for k, v in props.items()})
        out[key] = existing
    return out


# ── Provider-resolution post-pass for provider="any" ────────────────────────
# Cloud-agnostic deps (prisma, mongoose, ioredis, …) emit provider="any".
# Once `resolve()` has produced `CloudResourceRef`s, this pass lifts the
# provider when (a) an env-var reference points to a known managed-cloud
# hostname pattern (rds.amazonaws.com, postgres.database.azure.com,
# cloudsql.googleapis.com), or (b) any sibling resource already revealed
# the cloud (e.g. a confirmed @aws-sdk/* hit means "aws" wins ties).

_HOSTNAME_HINTS: tuple[tuple[str, str], ...] = (
    # (substring, provider)
    (".rds.amazonaws.com",            "aws"),
    (".cache.amazonaws.com",          "aws"),
    (".s3.amazonaws.com",             "aws"),
    (".dynamodb.",                    "aws"),
    (".redshift.amazonaws.com",       "aws"),
    (".aws.com",                      "aws"),
    (".database.azure.com",           "azure"),
    (".database.windows.net",         "azure"),
    (".redis.cache.windows.net",      "azure"),
    (".blob.core.windows.net",        "azure"),
    (".cosmos.azure.com",             "azure"),
    (".servicebus.windows.net",       "azure"),
    (".cloudsql.googleapis.com",      "gcp"),
    (".googleapis.com",               "gcp"),
    (".firebaseio.com",               "gcp"),
    (".run.app",                      "gcp"),
)


def finalise_provider_any(
    resources: list,
    *,
    env_values: dict[str, str] | None = None,
    target_cloud: str = "",
) -> int:
    """Mutate `resources` in place, lifting `provider="any"` to a
    concrete provider when evidence is available.  Returns the number
    of resources lifted.

    Resolution order:
      1. env-var connection-string hostname hint (highest signal)
      2. siblings with already-resolved AWS/Azure/GCP provider
      3. wizard's `target_cloud` (lowest-signal tie-breaker)
    """
    env_values = env_values or {}
    # Collect siblings' confirmed providers as a hint for ties.
    confirmed: list[str] = [getattr(r, "properties", {}).get("provider", "")
                            for r in resources]
    confirmed = [p for p in confirmed if p in ("aws", "azure", "gcp")]
    sibling_hint = max(set(confirmed), key=confirmed.count) if confirmed else ""

    lifted = 0
    for r in resources:
        props = getattr(r, "properties", None) or {}
        if props.get("provider") != "any":
            continue
        # 1. env-var hostname hint
        env_var = props.get("env_var", "")
        host_value = env_values.get(env_var, "") if env_var else ""
        new_provider = ""
        if host_value:
            for needle, prov in _HOSTNAME_HINTS:
                if needle in host_value:
                    new_provider = prov
                    break
        # 2. sibling hint
        if not new_provider and sibling_hint:
            new_provider = sibling_hint
        # 3. wizard target cloud
        if not new_provider and target_cloud in ("aws", "azure", "gcp"):
            new_provider = target_cloud
        if new_provider and new_provider != "any":
            props["provider"] = new_provider
            props["provider_resolved_via"] = (
                "env_hostname" if host_value else
                "sibling"      if sibling_hint else
                "target_cloud"
            )
            lifted += 1
    return lifted


def scan_grep_lines(lines: Iterable[str]) -> list[ScanHit]:
    """Re-scan each `filepath:lineno:content` line from `vcs.grep_repo`
    against the full SDK catalog and return the resulting ScanHits.

    The mega-pattern that produced these lines is intentionally coarse
    (it's optimised for recall in a single sandbox round-trip); the
    precise per-pattern logic — argument capture, env-var fallback — is
    re-applied here.  Lines whose `lineno` field is non-numeric or that
    are clearly grep diagnostics (`Binary file X matches`) are skipped.
    """
    hits: list[ScanHit] = []
    for raw in lines:
        # `filepath:lineno:content` — split on the first two colons only,
        # since both filepath and content can legitimately contain `:`.
        parts = raw.split(":", 2)
        if len(parts) < 3:
            continue
        filepath, lineno_s, content = parts
        try:
            line_no = int(lineno_s)
        except ValueError:
            continue
        # Run the precise catalog against the single content line; the
        # `scan` helper reports relative line numbers (1-based), so
        # rebase them onto the real lineno from grep.
        for h in scan(content, service_name="", file=filepath):
            hits.append(ScanHit(
                kind=h.kind,
                provider=h.provider,
                iam_actions=h.iam_actions,
                resource_name=h.resource_name,
                env_var_ref=h.env_var_ref,
                file=filepath,
                line=line_no,
                snippet=h.snippet,
                sdk_label=h.sdk_label,
            ))
    return hits
