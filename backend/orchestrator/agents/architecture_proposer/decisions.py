"""Phase 3 — deterministic decisions derived from Phase-2 signals.

The architecture_proposer's LLM call still picks the default compute
platform, networking shape, ingress, and data-service SKUs.  Everything
this module produces is *deterministic* and reads only the structured
schema slots Phase 2 wrote into the `ArchitectureReport`.  Anything
unambiguous belongs here, not in the LLM prompt:

  * Per-service compute platforms (`STATIC_SITE` → S3+CloudFront, etc.)
  * Mobile/desktop client exclusion
  * NAT-gateway / sticky-sessions / GPU-instance flags
  * Compliance overrides (KMS-everywhere, multi-AZ, region pin)
  * Observability infra (OTLP collector, APM sidecars)
  * Feature-flag relays

Why pull these out of the LLM: every one of these is a 1-to-1 mapping
the LLM was previously guessing badly (e.g. it'd happily put a Vite
SPA on ECS Fargate or skip the OTLP collector even with OpenTelemetry
imports everywhere).  Determinism here means the proposer's output is
reproducible and the iac_generator stops getting LLM-flavoured surprises.
"""
from __future__ import annotations
from dataclasses import dataclass, field

from backend.shared.schemas.pipeline_state import (
    ArchitectureReport, DeploymentArchitecture,
    ServiceInfo, ServiceKind,
)


# ── (cloud, ServiceKind) → platform slug ─────────────────────────────────────
# Values are intentionally STRING slugs (not ComputePlatform enum members) so
# we can express platforms that don't fit the existing enum vocabulary —
# `s3_cloudfront`, `lambda_cron`, `sagemaker_endpoint`, `eventbridge_lambda`.
# The iac_generator consumes them via the per-platform stack maps in
# rag.py + the composer recipes.

_PLATFORM_BY_KIND: dict[tuple[str, ServiceKind], str] = {
    # ── AWS ──────────────────────────────────────────────────────────
    ("aws", ServiceKind.STATIC_SITE):     "s3_cloudfront",
    ("aws", ServiceKind.SSR_APP):         "lambda_edge",       # Next.js SSR on Lambda@Edge
    ("aws", ServiceKind.FUNCTION):        "lambda",
    ("aws", ServiceKind.CRON_JOB):        "eventbridge_lambda",
    ("aws", ServiceKind.BATCH_JOB):       "aws_batch",
    ("aws", ServiceKind.WEBSOCKET):       "apigw_ws_lambda",
    ("aws", ServiceKind.GRPC):            "ecs_fargate",       # ALB doesn't terminate gRPC well; Fargate behind NLB
    ("aws", ServiceKind.ML_INFERENCE):    "sagemaker_endpoint",
    ("aws", ServiceKind.WORKER):          "ecs_fargate",       # async queue consumer
    # ── Azure ────────────────────────────────────────────────────────
    ("azure", ServiceKind.STATIC_SITE):   "static_web_apps",
    ("azure", ServiceKind.SSR_APP):       "azure_container_apps",
    ("azure", ServiceKind.FUNCTION):      "azure_functions",
    ("azure", ServiceKind.CRON_JOB):      "logic_app_recurrence",
    ("azure", ServiceKind.BATCH_JOB):     "container_app_job",
    ("azure", ServiceKind.WEBSOCKET):     "azure_container_apps",
    ("azure", ServiceKind.GRPC):          "azure_container_apps",
    ("azure", ServiceKind.ML_INFERENCE):  "aml_endpoint",
    ("azure", ServiceKind.WORKER):        "azure_container_apps",
    # ── GCP ──────────────────────────────────────────────────────────
    ("gcp", ServiceKind.STATIC_SITE):     "gcs_cdn",
    ("gcp", ServiceKind.SSR_APP):         "cloud_run",
    ("gcp", ServiceKind.FUNCTION):        "gcp_functions",
    ("gcp", ServiceKind.CRON_JOB):        "cloud_scheduler_run",
    ("gcp", ServiceKind.BATCH_JOB):       "cloud_run_jobs",
    ("gcp", ServiceKind.WEBSOCKET):       "cloud_run",
    ("gcp", ServiceKind.GRPC):            "cloud_run",
    ("gcp", ServiceKind.ML_INFERENCE):    "vertex_endpoint",
    ("gcp", ServiceKind.WORKER):          "cloud_run",
}


# Mobile / desktop services produce no infra — the iac_generator filter
# uses this sentinel value to skip them entirely.
EXCLUDE_PLATFORM = "EXCLUDE"


def _norm_cloud(cloud) -> str:
    """Accept CloudProvider enum or string; return canonical 'aws'/'azure'/'gcp'."""
    raw = str(getattr(cloud, "value", cloud) or "").lower()
    if "azur" in raw:
        return "azure"
    if "gcp" in raw or "google" in raw:
        return "gcp"
    return "aws"


# ── Per-service platform mapping ─────────────────────────────────────────────

def _platform_for(service: ServiceInfo, cloud: str) -> str:
    """Return the platform slug for one service, or "" when the default
    `compute_platform` should apply (plain ServiceKind.SERVICE).

    Mobile/desktop clients are mapped to EXCLUDE_PLATFORM — the iac_generator
    drops them from the deployable set.
    """
    if service.kind in {ServiceKind.MOBILE_CLIENT, ServiceKind.DESKTOP_CLIENT}:
        return EXCLUDE_PLATFORM
    if service.kind == ServiceKind.SERVICE:
        return ""
    return _PLATFORM_BY_KIND.get((cloud, service.kind), "")


# ── Aggregated decision builder ──────────────────────────────────────────────

@dataclass
class _DecisionInputs:
    cloud:    str
    services: list[ServiceInfo]
    report:   ArchitectureReport


def _build_service_platforms(inp: _DecisionInputs) -> dict[str, str]:
    out: dict[str, str] = {}
    for svc in inp.services:
        platform = _platform_for(svc, inp.cloud)
        if platform:
            out[svc.name] = platform
    return out


def _needs_sticky_sessions(inp: _DecisionInputs) -> bool:
    """Any long-lived-connection service forces sticky LB / cookie affinity."""
    return any(
        getattr(s.runtime_signals, "long_lived_connections", False)
        for s in inp.services
    )


def _needs_nat_gateway(inp: _DecisionInputs) -> bool:
    """A NAT gateway is required when any service inside the VPC needs
    outbound internet access.  We approximate this as: any service that
    references a cloud SDK (CloudResourceRef present anywhere) OR has an
    ExternalService dependency.  Conservative — false-positives just cost
    NAT data-processing fees, false-negatives break the deployment."""
    report = inp.report
    has_cloud_refs = bool(report.required_cloud_resources)
    has_external_svc = bool(report.external_services)
    return has_cloud_refs or has_external_svc


def _needs_otlp_collector(inp: _DecisionInputs) -> bool:
    return any(
        getattr(b, "needs_collector", False)
        for b in (inp.report.observability_backends or [])
    )


def _apm_sidecars(inp: _DecisionInputs) -> list[str]:
    """Backend kinds that need an in-pod / per-task APM agent."""
    return sorted({
        getattr(b, "kind", "")
        for b in (inp.report.observability_backends or [])
        if getattr(b, "needs_sidecar", False) and getattr(b, "kind", "")
    })


def _flag_relays(inp: _DecisionInputs) -> list[str]:
    return sorted({
        getattr(f, "provider", "")
        for f in (inp.report.feature_flag_backends or [])
        if getattr(f, "needs_relay", False) and getattr(f, "provider", "")
    })


def _compliance_overrides(inp: _DecisionInputs) -> tuple[bool, bool, str]:
    """Return (enforce_kms, enforce_multi_az, pinned_region)."""
    sig = inp.report.compliance_signals
    enforce_kms = bool(sig.pii_detected or sig.hipaa_indicated)
    enforce_ma  = bool(sig.hipaa_indicated)
    pinned      = sig.region_pins[0] if sig.region_pins else ""
    return enforce_kms, enforce_ma, pinned


# ── Public entry point ──────────────────────────────────────────────────────

def apply_decisions(
    proposed: DeploymentArchitecture,
    report:   ArchitectureReport,
) -> DeploymentArchitecture:
    """Return a new `DeploymentArchitecture` with Phase-3 decision fields
    populated from `report`.  Original LLM-authored fields (compute_platform,
    networking, data_services, ingress, observability, recipe_hint,
    rationale) are preserved.

    `multi_az` is upgraded to True whenever compliance demands it, but
    never downgraded.
    """
    inp = _DecisionInputs(
        cloud    = _norm_cloud(proposed.cloud),
        services = report.services or [],
        report   = report,
    )

    service_platforms = _build_service_platforms(inp)
    sticky            = _needs_sticky_sessions(inp)
    nat               = _needs_nat_gateway(inp)
    otlp_collector    = _needs_otlp_collector(inp)
    apm_sidecars      = _apm_sidecars(inp)
    flag_relays       = _flag_relays(inp)
    enforce_kms, enforce_ma, pinned_region = _compliance_overrides(inp)

    return proposed.model_copy(update={
        "service_platforms":      service_platforms,
        "needs_sticky_sessions":  sticky,
        "needs_nat_gateway":      nat,
        "needs_otlp_collector":   otlp_collector,
        "needs_apm_sidecars":     apm_sidecars,
        "needs_flag_relays":      flag_relays,
        "enforce_kms_everywhere": enforce_kms,
        "enforce_multi_az":       enforce_ma,
        "pinned_region":          pinned_region,
        # Compliance-driven HA: never downgrade.
        "multi_az":               proposed.multi_az or enforce_ma,
    })
