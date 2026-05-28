"""Unit tests for Phase 3 — architecture_proposer decision layer."""
from backend.orchestrator.agents.architecture_proposer.decisions import (
    apply_decisions, _platform_for, EXCLUDE_PLATFORM,
)
from backend.shared.schemas.pipeline_state import (
    ArchitectureReport, ArchitectureType,
    DeploymentArchitecture, CloudProvider, ComputePlatform,
    ServiceInfo, ServiceKind, RuntimeSignals,
    ObservabilityBackend, FeatureFlagBackend, ComplianceSignals,
    CloudResourceRef, ExternalService, ExternalServiceType,
)


def _arch_report(services=None, **kwargs) -> ArchitectureReport:
    return ArchitectureReport(
        services=services or [],
        architecture_type=ArchitectureType.MICROSERVICES,
        **kwargs,
    )


def _proposed(cloud="aws", platform=ComputePlatform.ECS_FARGATE,
              multi_az=False) -> DeploymentArchitecture:
    return DeploymentArchitecture(
        cloud=CloudProvider(cloud),
        compute_platform=platform,
        multi_az=multi_az,
    )


# ── _platform_for ───────────────────────────────────────────────────────────

def test_platform_for_plain_service_returns_empty():
    svc = ServiceInfo(name="api", path="api", language="Python",
                      kind=ServiceKind.SERVICE)
    assert _platform_for(svc, "aws") == ""


def test_platform_for_static_site_aws():
    svc = ServiceInfo(name="web", path="web", language="JavaScript",
                      kind=ServiceKind.STATIC_SITE)
    assert _platform_for(svc, "aws") == "s3_cloudfront"


def test_platform_for_static_site_azure():
    svc = ServiceInfo(name="web", path="web", language="JavaScript",
                      kind=ServiceKind.STATIC_SITE)
    assert _platform_for(svc, "azure") == "static_web_apps"


def test_platform_for_static_site_gcp():
    svc = ServiceInfo(name="web", path="web", language="JavaScript",
                      kind=ServiceKind.STATIC_SITE)
    assert _platform_for(svc, "gcp") == "gcs_cdn"


def test_platform_for_function_per_cloud():
    svc = ServiceInfo(name="thumb", path=".", language="Python",
                      kind=ServiceKind.FUNCTION)
    assert _platform_for(svc, "aws")   == "lambda"
    assert _platform_for(svc, "azure") == "azure_functions"
    assert _platform_for(svc, "gcp")   == "gcp_functions"


def test_platform_for_cron_per_cloud():
    svc = ServiceInfo(name="nightly", path=".", language="Python",
                      kind=ServiceKind.CRON_JOB)
    assert _platform_for(svc, "aws")   == "eventbridge_lambda"
    assert _platform_for(svc, "azure") == "logic_app_recurrence"
    assert _platform_for(svc, "gcp")   == "cloud_scheduler_run"


def test_platform_for_ml_inference_per_cloud():
    svc = ServiceInfo(name="infer", path=".", language="Python",
                      kind=ServiceKind.ML_INFERENCE)
    assert _platform_for(svc, "aws")   == "sagemaker_endpoint"
    assert _platform_for(svc, "azure") == "aml_endpoint"
    assert _platform_for(svc, "gcp")   == "vertex_endpoint"


def test_platform_for_mobile_client_is_excluded():
    svc = ServiceInfo(name="ios-app", path="ios", language="Swift",
                      kind=ServiceKind.MOBILE_CLIENT)
    assert _platform_for(svc, "aws") == EXCLUDE_PLATFORM


def test_platform_for_desktop_client_is_excluded():
    svc = ServiceInfo(name="electron", path="desktop", language="JavaScript",
                      kind=ServiceKind.DESKTOP_CLIENT)
    assert _platform_for(svc, "aws") == EXCLUDE_PLATFORM


# ── apply_decisions: service_platforms ──────────────────────────────────────

def test_apply_decisions_per_service_platforms():
    report = _arch_report(services=[
        ServiceInfo(name="api",    path="api",    language="Python",
                    kind=ServiceKind.SERVICE),     # → uses default
        ServiceInfo(name="web",    path="web",    language="TypeScript",
                    kind=ServiceKind.STATIC_SITE),
        ServiceInfo(name="thumb",  path="fns",    language="Python",
                    kind=ServiceKind.FUNCTION),
        ServiceInfo(name="ios",    path="ios",    language="Swift",
                    kind=ServiceKind.MOBILE_CLIENT),
    ])
    out = apply_decisions(_proposed(cloud="aws"), report)
    # `api` is a plain SERVICE — no override entry.
    assert "api" not in out.service_platforms
    assert out.service_platforms["web"]   == "s3_cloudfront"
    assert out.service_platforms["thumb"] == "lambda"
    assert out.service_platforms["ios"]   == EXCLUDE_PLATFORM


# ── apply_decisions: sticky-sessions / NAT ──────────────────────────────────

def test_apply_decisions_websocket_triggers_sticky():
    svc = ServiceInfo(name="chat", path="chat", language="Python",
                      kind=ServiceKind.WEBSOCKET,
                      runtime_signals=RuntimeSignals(long_lived_connections=True))
    report = _arch_report(services=[svc])
    out = apply_decisions(_proposed(), report)
    assert out.needs_sticky_sessions is True


def test_apply_decisions_no_sticky_when_no_long_lived():
    svc = ServiceInfo(name="api", path="api", language="Python")
    report = _arch_report(services=[svc])
    out = apply_decisions(_proposed(), report)
    assert out.needs_sticky_sessions is False


def test_apply_decisions_nat_gateway_when_cloud_sdk_refs_present():
    report = _arch_report(
        services=[ServiceInfo(name="api", path="api", language="Python")],
        required_cloud_resources=[CloudResourceRef(kind="s3_bucket", name="uploads")],
    )
    out = apply_decisions(_proposed(), report)
    assert out.needs_nat_gateway is True


def test_apply_decisions_nat_gateway_when_external_services_present():
    report = _arch_report(
        services=[ServiceInfo(name="api", path="api", language="Python")],
        external_services=[ExternalService(
            type=ExternalServiceType.DATABASE, name="postgres", subtype="postgres",
        )],
    )
    out = apply_decisions(_proposed(), report)
    assert out.needs_nat_gateway is True


def test_apply_decisions_no_nat_when_isolated_static_site():
    report = _arch_report(services=[
        ServiceInfo(name="web", path="web", language="TypeScript",
                    kind=ServiceKind.STATIC_SITE),
    ])
    out = apply_decisions(_proposed(), report)
    assert out.needs_nat_gateway is False


# ── apply_decisions: observability ──────────────────────────────────────────

def test_apply_decisions_otlp_collector_when_needs_collector():
    report = _arch_report(
        services=[ServiceInfo(name="api", path="api", language="Python")],
        observability_backends=[ObservabilityBackend(
            kind="otlp", needs_collector=True,
        )],
    )
    out = apply_decisions(_proposed(), report)
    assert out.needs_otlp_collector is True


def test_apply_decisions_apm_sidecars_aggregated_from_backends():
    report = _arch_report(
        services=[ServiceInfo(name="api", path="api", language="Python")],
        observability_backends=[
            ObservabilityBackend(kind="datadog",  needs_sidecar=True),
            ObservabilityBackend(kind="newrelic", needs_sidecar=True),
            ObservabilityBackend(kind="sentry",   needs_sidecar=False),
        ],
    )
    out = apply_decisions(_proposed(), report)
    assert out.needs_apm_sidecars == ["datadog", "newrelic"]


def test_apply_decisions_no_sidecars_when_only_saas_backends():
    report = _arch_report(
        services=[ServiceInfo(name="api", path="api", language="Python")],
        observability_backends=[
            ObservabilityBackend(kind="sentry",     needs_sidecar=False),
            ObservabilityBackend(kind="prometheus", needs_sidecar=False),
        ],
    )
    out = apply_decisions(_proposed(), report)
    assert out.needs_apm_sidecars == []


# ── apply_decisions: feature-flag relays ────────────────────────────────────

def test_apply_decisions_flag_relays_aggregated():
    report = _arch_report(
        services=[ServiceInfo(name="api", path="api", language="Python")],
        feature_flag_backends=[
            FeatureFlagBackend(provider="unleash",      needs_relay=True),
            FeatureFlagBackend(provider="launchdarkly", needs_relay=False),
        ],
    )
    out = apply_decisions(_proposed(), report)
    assert out.needs_flag_relays == ["unleash"]


# ── apply_decisions: compliance overrides ───────────────────────────────────

def test_apply_decisions_pii_only_enables_kms():
    report = _arch_report(
        services=[ServiceInfo(name="api", path="api", language="Python")],
        compliance_signals=ComplianceSignals(
            pii_detected=True, pii_fields=["ssn"],
        ),
    )
    out = apply_decisions(_proposed(), report)
    assert out.enforce_kms_everywhere is True
    assert out.enforce_multi_az is False    # PII alone doesn't force HA


def test_apply_decisions_hipaa_enables_kms_and_multi_az():
    report = _arch_report(
        services=[ServiceInfo(name="api", path="api", language="Python")],
        compliance_signals=ComplianceSignals(hipaa_indicated=True),
    )
    out = apply_decisions(_proposed(multi_az=False), report)
    assert out.enforce_kms_everywhere is True
    assert out.enforce_multi_az is True
    # multi_az is upgraded but never downgraded.
    assert out.multi_az is True


def test_apply_decisions_hipaa_does_not_downgrade_multi_az():
    report = _arch_report(
        services=[ServiceInfo(name="api", path="api", language="Python")],
        compliance_signals=ComplianceSignals(hipaa_indicated=False),
    )
    out = apply_decisions(_proposed(multi_az=True), report)
    assert out.multi_az is True


def test_apply_decisions_pinned_region_from_compliance():
    report = _arch_report(
        services=[ServiceInfo(name="api", path="api", language="Python")],
        compliance_signals=ComplianceSignals(region_pins=["eu-west-1", "EU"]),
    )
    out = apply_decisions(_proposed(), report)
    # First region pin wins (deterministic).
    assert out.pinned_region == "eu-west-1"


def test_apply_decisions_no_compliance_means_no_overrides():
    report = _arch_report(
        services=[ServiceInfo(name="api", path="api", language="Python")],
    )
    out = apply_decisions(_proposed(), report)
    assert out.enforce_kms_everywhere is False
    assert out.enforce_multi_az      is False
    assert out.pinned_region          == ""


# ── apply_decisions: preserves LLM-authored fields ──────────────────────────

def test_apply_decisions_preserves_compute_platform_and_rationale():
    base = _proposed(cloud="aws", platform=ComputePlatform.ECS_FARGATE).model_copy(
        update={
            "compute_platform": ComputePlatform.ECS_FARGATE,
            "ingress":          "alb",
            "observability":    "cloudwatch",
            "rationale":        "small workload, single region",
            "recipe_hint":      "aws_ecs_fargate_minimal",
        },
    )
    report = _arch_report(services=[
        ServiceInfo(name="api", path="api", language="Python"),
    ])
    out = apply_decisions(base, report)
    assert out.compute_platform == ComputePlatform.ECS_FARGATE
    assert out.ingress          == "alb"
    assert out.observability    == "cloudwatch"
    assert out.recipe_hint      == "aws_ecs_fargate_minimal"
    assert out.rationale        == "small workload, single region"


# ── End-to-end smoke ────────────────────────────────────────────────────────

def test_apply_decisions_full_realistic_input():
    """A mixed-workload AWS deployment: SPA + API + cron + worker, with
    Datadog APM, Unleash flags, and PII detected."""
    services = [
        ServiceInfo(name="web", path="apps/web", language="TypeScript",
                    kind=ServiceKind.STATIC_SITE),
        ServiceInfo(name="api", path="apps/api", language="Python",
                    kind=ServiceKind.SERVICE,
                    runtime_signals=RuntimeSignals(long_lived_connections=True)),
        ServiceInfo(name="nightly", path="apps/nightly", language="Python",
                    kind=ServiceKind.CRON_JOB,
                    runtime_signals=RuntimeSignals(spot_eligible=True)),
        ServiceInfo(name="worker", path="apps/worker", language="Python",
                    kind=ServiceKind.WORKER),
        ServiceInfo(name="ios", path="ios", language="Swift",
                    kind=ServiceKind.MOBILE_CLIENT),
    ]
    report = _arch_report(
        services=services,
        required_cloud_resources=[CloudResourceRef(kind="s3_bucket", name="uploads")],
        observability_backends=[
            ObservabilityBackend(kind="datadog", needs_sidecar=True),
            ObservabilityBackend(kind="otlp",    needs_collector=True),
        ],
        feature_flag_backends=[FeatureFlagBackend(provider="unleash", needs_relay=True)],
        compliance_signals=ComplianceSignals(pii_detected=True, pii_fields=["ssn"]),
    )
    out = apply_decisions(_proposed(cloud="aws"), report)
    # Per-service platforms — `api` SHOULD NOT appear (plain SERVICE)
    assert out.service_platforms["web"]     == "s3_cloudfront"
    assert out.service_platforms["nightly"] == "eventbridge_lambda"
    assert out.service_platforms["worker"]  == "ecs_fargate"
    assert out.service_platforms["ios"]     == EXCLUDE_PLATFORM
    assert "api" not in out.service_platforms
    # Cross-cutting flags
    assert out.needs_sticky_sessions     is True   # api has long-lived
    assert out.needs_nat_gateway         is True   # s3 ref present
    assert out.needs_otlp_collector      is True
    assert out.needs_apm_sidecars        == ["datadog"]
    assert out.needs_flag_relays         == ["unleash"]
    # Compliance — PII without HIPAA: KMS yes, multi-AZ no.
    assert out.enforce_kms_everywhere    is True
    assert out.enforce_multi_az          is False
    assert out.pinned_region             == ""
