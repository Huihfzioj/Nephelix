"""Tests for Module A — manifest-driven cloud-resource detection.

These tests guard the pattern table against accidental regressions and
exercise the exact-name + prefix-match dispatch.
"""
from backend.orchestrator.agents.code_intelligence.dependency_cloud_resolver import (
    DEP_TO_RESOURCE, resolve_dependencies, known_dep_count,
)
from backend.shared.schemas.pipeline_state import (
    ServiceInfo, _ALLOWED_RESOURCE_KINDS,
)


def _svc(name="root", path=".") -> ServiceInfo:
    return ServiceInfo(name=name, path=path, language="Python")


# ── Table integrity ─────────────────────────────────────────────────────────

def test_pattern_table_kinds_are_in_schema_vocabulary():
    """Every kind we emit must be in _ALLOWED_RESOURCE_KINDS so the
    Pydantic CloudResourceRef won't reject our hits at validate time."""
    bad = [name for name, spec in DEP_TO_RESOURCE.items()
           if spec.kind and spec.kind not in _ALLOWED_RESOURCE_KINDS]
    assert not bad, f"unknown kinds emitted by Module A: {bad}"


def test_pattern_table_is_not_accidentally_empty():
    assert known_dep_count() > 100, "Module A coverage shrunk unexpectedly"


def test_aws_azure_gcp_each_have_at_least_one_entry():
    by_provider = {"aws": 0, "azure": 0, "gcp": 0, "any": 0}
    for spec in DEP_TO_RESOURCE.values():
        if spec.provider in by_provider:
            by_provider[spec.provider] += 1
    assert by_provider["aws"]   > 5
    assert by_provider["azure"] > 5
    assert by_provider["gcp"]   > 5
    assert by_provider["any"]   > 5


# ── Exact-name dispatch ─────────────────────────────────────────────────────

def test_amplify_packages_emit_no_resource_by_presence():
    """Amplify Gen 2 packages are authoritative-detected by Module B
    (amplify_reader reading amplify/*/resource.ts), NOT by package
    presence — the `@aws-amplify/backend` CLI umbrella transitively
    pulls backend-storage/-function/-secret/-auth regardless of what the
    app configures, which produced phantom S3/Lambda/Secrets/Cognito."""
    for pkg in ("@aws-amplify/backend-storage", "@aws-amplify/storage",
                "@aws-amplify/backend-function", "@aws-amplify/backend-secret",
                "@aws-amplify/auth", "@aws-amplify/ai-constructs",
                "@aws-amplify/datastore", "@aws-amplify/backend-data"):
        hits = resolve_dependencies({"node": {pkg: "1.0.0"}}, [_svc()])
        assert hits == [], f"{pkg} should emit no resource by presence"


def test_azure_cosmos_dep_emits_cosmos_account_hit():
    deps = {"node": {"@azure/cosmos": "4.0.0"}}
    hits = resolve_dependencies(deps, [_svc()])
    assert len(hits) == 1
    assert hits[0].kind == "cosmos_account"
    assert hits[0].provider == "azure"


def test_gcp_storage_python_dep_emits_gcs_bucket_hit():
    deps = {"python": {"google-cloud-storage": "2.10.0"}}
    hits = resolve_dependencies(deps, [_svc()])
    assert len(hits) == 1
    assert hits[0].kind == "gcs_bucket"
    assert hits[0].provider == "gcp"


def test_prisma_is_provider_any():
    deps = {"node": {"prisma": "5.0.0"}}
    hits = resolve_dependencies(deps, [_svc()])
    assert len(hits) == 1
    assert hits[0].kind == "sql_database"
    assert hits[0].provider == "any"


def test_openai_is_external_saas_provider():
    deps = {"node": {"openai": "4.0.0"}}
    hits = resolve_dependencies(deps, [_svc()])
    assert len(hits) == 1
    assert hits[0].kind == "ai_model_endpoint"
    assert hits[0].provider == "openai"


# ── Prefix dispatch ─────────────────────────────────────────────────────────

def test_aws_sdk_client_packages_emit_no_resource_by_presence():
    """Granular @aws-sdk/client-* packages are NOT resource-mapped by
    presence — they appear transitively far too often (phantom RDS/SSM/
    CloudWatch on recipe-ai).  The call-site scanner owns AWS SDK v3
    detection.  Module A only records the family flag (kind="")."""
    for pkg in ("@aws-sdk/client-s3", "@aws-sdk/client-rds",
                "@aws-sdk/client-ssm", "@aws-sdk/client-cloudwatch-logs",
                "@aws-sdk/client-translate"):
        hits = resolve_dependencies({"node": {pkg: "3.500.0"}}, [_svc()])
        assert hits == [], f"{pkg} should not emit a resource by presence"


# ── Umbrella entries don't emit ─────────────────────────────────────────────

def test_aws_amplify_umbrella_emits_no_resource():
    """`aws-amplify` is recognised but doesn't pin a specific service —
    the feature packages do."""
    deps = {"node": {"aws-amplify": "6.0.0"}}
    hits = resolve_dependencies(deps, [_svc()])
    assert hits == []


def test_boto3_alone_emits_no_resource():
    """boto3 is umbrella; specific service detection comes from call
    sites or `@aws-sdk/client-*` prefix matches in JS counterparts."""
    deps = {"python": {"boto3": "1.34.0"}}
    hits = resolve_dependencies(deps, [_svc()])
    assert hits == []


# ── Aggregation across managers ─────────────────────────────────────────────

def test_aggregates_across_multiple_package_managers():
    deps = {
        "node":   {"@azure/storage-blob": "12", "ioredis": "5"},
        "python": {"google-cloud-storage": "2"},
    }
    hits = resolve_dependencies(deps, [_svc()])
    kinds = sorted({h.kind for h in hits})
    assert "storage_account" in kinds   # @azure/storage-blob
    assert "kv_cache" in kinds          # ioredis
    assert "gcs_bucket" in kinds        # google-cloud-storage


def test_legacy_flat_dependencies_shape_supported():
    """Pre-nested dependency shape: {"foo": "1.0", "bar": "2.0"} treated
    as language-agnostic.  Used by older parsed_service_data."""
    deps = {"@azure/storage-blob": "12", "prisma": "5"}
    hits = resolve_dependencies(deps, [_svc()])
    kinds = sorted({h.kind for h in hits})
    assert kinds == ["sql_database", "storage_account"]


def test_empty_deps_yields_empty_hits():
    assert resolve_dependencies({}, [_svc()]) == []
    assert resolve_dependencies(None, [_svc()]) == []  # type: ignore[arg-type]
