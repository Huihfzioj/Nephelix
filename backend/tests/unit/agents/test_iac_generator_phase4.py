"""Unit tests for Phase 4 — iac_generator consumption of Phase-2/3 signals.

Covers:
  * The new `_REQUIRED_STACK` keys exist for every Phase-3 platform slug
    the architecture_proposer can emit.
  * `_CLOUD_RESOURCE_KIND_STACK` covers the catalog's resource kinds.
  * `_phase2_signal_block` renders each schema slot into a directly-
    actionable section and stays empty when nothing was detected.
"""
from backend.orchestrator.agents.iac_generator.rag import (
    _REQUIRED_STACK, _CLOUD_RESOURCE_KIND_STACK,
)
from backend.orchestrator.agents.iac_generator.agent import (
    _phase2_signal_block,
)
from backend.orchestrator.agents.architecture_proposer.decisions import (
    _PLATFORM_BY_KIND, EXCLUDE_PLATFORM,
)
from backend.shared.schemas.pipeline_state import (
    ArchitectureReport, ArchitectureType,
    CloudResourceRef, CodeReference, DomainRequirement,
    ObservabilityBackend, AuthProvider, FeatureFlagBackend, SecretsBackend,
    WorkflowDefinition, DataPlatformIntegration, ComplianceSignals,
)


# ── Stack coverage invariants ────────────────────────────────────────────────

def test_every_platform_by_kind_value_has_a_required_stack():
    """If the proposer can emit a platform slug, the iac_generator MUST
    have a stack ready for it.  Anything else means the RAG layer will
    silently skip schema retrieval and the LLM will hallucinate."""
    cloud_to_kb = {"aws": "aws", "azure": "azurerm", "gcp": "google"}
    missing: list[tuple[str, str]] = []
    for (cloud, _kind), platform_slug in _PLATFORM_BY_KIND.items():
        if not platform_slug or platform_slug == EXCLUDE_PLATFORM:
            continue
        kb_provider = cloud_to_kb[cloud]
        if (kb_provider, platform_slug) not in _REQUIRED_STACK:
            missing.append((kb_provider, platform_slug))
    assert not missing, (
        f"platform slugs the proposer emits but iac_generator has no "
        f"_REQUIRED_STACK for: {sorted(set(missing))}"
    )


def test_resource_kind_stack_covers_catalog_kinds_for_aws():
    """Every AWS resource kind the cloud_sdk_resolver can emit should have
    at least its primary terraform resource in _CLOUD_RESOURCE_KIND_STACK,
    so the iac_generator's RAG layer knows the lifecycle resources too."""
    expected_aws = {
        "s3_bucket", "sqs_queue", "sns_topic", "dynamodb_table",
        "secrets_manager_secret", "ssm_parameter", "kms_key",
        "ses_domain", "ecr_repository", "eventbridge_rule",
    }
    have_aws = {k for (p, k) in _CLOUD_RESOURCE_KIND_STACK if p == "aws"}
    missing = expected_aws - have_aws
    assert not missing, f"AWS kinds with no lifecycle stack: {sorted(missing)}"


def test_s3_bucket_lifecycle_stack_includes_safety_resources():
    stack = _CLOUD_RESOURCE_KIND_STACK[("aws", "s3_bucket")]
    assert "aws_s3_bucket"                          in stack
    assert "aws_s3_bucket_versioning"               in stack
    assert "aws_s3_bucket_server_side_encryption_configuration" in stack
    assert "aws_s3_bucket_public_access_block"      in stack


def test_secrets_manager_kind_stack_includes_version():
    stack = _CLOUD_RESOURCE_KIND_STACK[("aws", "secrets_manager_secret")]
    assert "aws_secretsmanager_secret"         in stack
    assert "aws_secretsmanager_secret_version" in stack


def test_s3_cloudfront_stack_includes_cert_and_dns():
    stack = _REQUIRED_STACK[("aws", "s3_cloudfront")]
    assert "aws_cloudfront_distribution"         in stack
    assert "aws_cloudfront_origin_access_control" in stack
    assert "aws_acm_certificate"                 in stack
    assert "aws_route53_record"                  in stack


def test_eventbridge_lambda_stack_includes_rule_target_permission():
    stack = _REQUIRED_STACK[("aws", "eventbridge_lambda")]
    assert "aws_lambda_function"            in stack
    assert "aws_cloudwatch_event_rule"      in stack
    assert "aws_cloudwatch_event_target"    in stack
    assert "aws_lambda_permission"          in stack
    assert "aws_cloudwatch_log_group"       in stack


def test_gcs_cdn_stack_includes_load_balancer_chain():
    stack = _REQUIRED_STACK[("google", "gcs_cdn")]
    assert "google_storage_bucket"                in stack
    assert "google_compute_backend_bucket"        in stack
    assert "google_compute_url_map"               in stack
    assert "google_compute_target_https_proxy"    in stack
    assert "google_compute_global_forwarding_rule" in stack
    assert "google_compute_managed_ssl_certificate" in stack


def test_sagemaker_endpoint_stack_includes_model_and_config():
    stack = _REQUIRED_STACK[("aws", "sagemaker_endpoint")]
    assert "aws_sagemaker_model"                  in stack
    assert "aws_sagemaker_endpoint_configuration" in stack
    assert "aws_sagemaker_endpoint"               in stack


# ── _phase2_signal_block rendering ───────────────────────────────────────────

def _empty_report(**kwargs) -> ArchitectureReport:
    return ArchitectureReport(architecture_type=ArchitectureType.MICROSERVICES, **kwargs)


def test_phase2_signal_block_empty_when_nothing_detected():
    assert _phase2_signal_block(_empty_report()) == ""


def test_phase2_signal_block_renders_required_cloud_resources():
    refs = [CloudResourceRef(
        kind="s3_bucket", name="uploads", used_by_services=["api"],
        iam_actions=["s3:PutObject"],
        references=[CodeReference(service_name="api", file="api/x.py", line=1)],
    )]
    out = _phase2_signal_block(_empty_report(required_cloud_resources=refs))
    assert "## Required Cloud Resources" in out
    assert "s3_bucket" in out
    assert "uploads"   in out
    assert "s3:PutObject" in out


def test_phase2_signal_block_uses_env_var_name_when_resource_name_blank():
    refs = [CloudResourceRef(
        kind="sqs_queue", name="",
        properties={"env_var": "JOB_QUEUE_URL"},
        used_by_services=["worker"],
        iam_actions=["sqs:SendMessage"],
    )]
    out = _phase2_signal_block(_empty_report(required_cloud_resources=refs))
    assert "JOB_QUEUE_URL" in out


def test_phase2_signal_block_renders_domains_with_tls_flag():
    domains = [DomainRequirement(host="api.acme.io", sources=["cors"], needs_tls=True)]
    out = _phase2_signal_block(_empty_report(domain_requirements=domains))
    assert "## Custom Domains & TLS" in out
    assert "api.acme.io"             in out
    assert "yes"                     in out


def test_phase2_signal_block_renders_observability_collector_and_sidecar():
    obs = [
        ObservabilityBackend(kind="otlp", needs_collector=True),
        ObservabilityBackend(kind="datadog", needs_sidecar=True),
    ]
    out = _phase2_signal_block(_empty_report(observability_backends=obs))
    assert "## Observability Backends" in out
    assert "otlp"     in out
    assert "datadog"  in out


def test_phase2_signal_block_renders_auth_cloud_native_flag():
    auth = [
        AuthProvider(provider="cognito", is_cloud_native=True),
        AuthProvider(provider="auth0",   is_cloud_native=False),
    ]
    out = _phase2_signal_block(_empty_report(auth_providers=auth))
    assert "## Auth Providers" in out
    assert "cognito" in out
    assert "auth0"   in out


def test_phase2_signal_block_renders_feature_flag_relay():
    flags = [
        FeatureFlagBackend(provider="unleash", needs_relay=True),
        FeatureFlagBackend(provider="launchdarkly", needs_relay=False),
    ]
    out = _phase2_signal_block(_empty_report(feature_flag_backends=flags))
    assert "Feature-Flag Backends" in out
    assert "unleash"      in out
    assert "launchdarkly" in out


def test_phase2_signal_block_renders_secrets_backend_when_set():
    out = _phase2_signal_block(_empty_report(
        secrets_backend=SecretsBackend.AWS_SECRETS_MANAGER,
    ))
    assert "## Secrets Backend"      in out
    assert "aws_secrets_manager"     in out


def test_phase2_signal_block_omits_secrets_backend_when_none():
    out = _phase2_signal_block(_empty_report(secrets_backend=SecretsBackend.NONE))
    assert "## Secrets Backend" not in out


def test_phase2_signal_block_renders_workflows():
    wf = [WorkflowDefinition(kind="step_functions", name="order", file="wf/order.asl.json")]
    out = _phase2_signal_block(_empty_report(workflows=wf))
    assert "## Workflows" in out
    assert "step_functions" in out
    assert "order"          in out


def test_phase2_signal_block_renders_data_platforms_with_provisioning_flag():
    integrations = [
        DataPlatformIntegration(kind="dbt", requires_provisioning=True),
        DataPlatformIntegration(kind="bigquery", requires_provisioning=False),
    ]
    out = _phase2_signal_block(_empty_report(data_integrations=integrations))
    assert "Data Platform Integrations" in out
    assert "dbt"      in out
    assert "bigquery" in out


def test_phase2_signal_block_renders_compliance_pii():
    out = _phase2_signal_block(_empty_report(
        compliance_signals=ComplianceSignals(
            pii_detected=True, pii_fields=["ssn", "passport_number"],
        ),
    ))
    assert "## Compliance" in out
    assert "ssn"           in out
    assert "passport_number" in out
    assert "KMS"           in out


def test_phase2_signal_block_renders_compliance_hipaa():
    out = _phase2_signal_block(_empty_report(
        compliance_signals=ComplianceSignals(hipaa_indicated=True),
    ))
    assert "HIPAA"     in out
    assert "multi-AZ"  in out


def test_phase2_signal_block_renders_compliance_region_pin():
    out = _phase2_signal_block(_empty_report(
        compliance_signals=ComplianceSignals(region_pins=["eu-west-1"]),
    ))
    assert "eu-west-1" in out
    assert "residency" in out


def test_phase2_signal_block_combined_all_sections_present():
    report = _empty_report(
        required_cloud_resources=[CloudResourceRef(kind="s3_bucket", name="uploads")],
        domain_requirements=[DomainRequirement(host="api.acme.io", sources=["cors"])],
        observability_backends=[ObservabilityBackend(kind="otlp", needs_collector=True)],
        auth_providers=[AuthProvider(provider="cognito", is_cloud_native=True)],
        feature_flag_backends=[FeatureFlagBackend(provider="unleash", needs_relay=True)],
        secrets_backend=SecretsBackend.AWS_SECRETS_MANAGER,
        workflows=[WorkflowDefinition(kind="step_functions", name="order", file="x.asl.json")],
        data_integrations=[DataPlatformIntegration(kind="dbt", requires_provisioning=True)],
        compliance_signals=ComplianceSignals(pii_detected=True, pii_fields=["ssn"]),
    )
    out = _phase2_signal_block(report)
    for header in (
        "## Required Cloud Resources",
        "## Custom Domains & TLS",
        "## Observability Backends",
        "## Auth Providers",
        "Feature-Flag Backends",
        "## Secrets Backend",
        "## Workflows",
        "Data Platform Integrations",
        "## Compliance",
    ):
        assert header in out, f"missing section: {header}"
