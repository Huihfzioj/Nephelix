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
            }
            by_key[key] = entry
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
    for entry in by_key.values():
        properties: dict[str, str] = {"provider": entry["provider"]}
        if entry["env_var"]:
            properties["env_var"] = entry["env_var"]
        if entry["_sdk_labels"]:
            properties["sdk"] = ",".join(sorted(entry["_sdk_labels"]))
        resources.append(CloudResourceRef(
            kind=entry["kind"],
            name=entry["name"],
            references=entry["references"],
            used_by_services=sorted(entry["used_by_services"]),
            iam_actions=sorted(entry["iam_actions"]),
            properties=properties,
        ))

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
