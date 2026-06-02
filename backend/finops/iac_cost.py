"""Pre-deployment cost estimation of generated Terraform via Infracost.

The FinOps agent runs this over `IaCOutput.terraform_files` (the HCL the
iac_generator produced) BEFORE anything is deployed, so the user sees the
projected monthly cost of an infrastructure change at review time — the
same number Infracost surfaces in a PR comment.

Infracost has its own embedded HCL parser, so it estimates a raw `.tf`
directory directly: no `terraform` binary, no cloud credentials, and no
`terraform plan` are required.  It does need:

  * the `infracost` binary on PATH (or `INFRACOST_BINARY_PATH`), and
  * a free Cloud Pricing API key in `INFRACOST_API_KEY`
    (`infracost auth login`), OR a self-hosted pricing endpoint in
    `INFRACOST_PRICING_API_ENDPOINT`.

Everything here degrades gracefully: when a prerequisite is missing or the
HCL fails to parse, we return an `IaCCostEstimate(available=False, error=…)`
rather than raising, so a missing estimate never fails the pipeline.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
from typing import Any, Optional

import re

from backend.shared.schemas.finops import (
    IaCCostComponent,
    IaCCostEstimate,
    IaCCostRecommendation,
    IaCResourceCost,
)

logger = logging.getLogger(__name__)

# Infracost parses HCL locally then makes one pricing API round-trip per
# product; 120s is generous headroom for a typical generated project.
_INFRACOST_TIMEOUT_S = 120


def _locate_binary(explicit: Optional[str] = None) -> Optional[str]:
    """Resolve the infracost executable, preferring an explicit override."""
    explicit = explicit or os.environ.get("INFRACOST_BINARY_PATH")
    if explicit:
        if os.path.isfile(explicit) and os.access(explicit, os.X_OK):
            return explicit
        logger.warning(
            "[finops] INFRACOST_BINARY_PATH=%s is not an executable file; "
            "falling back to PATH lookup", explicit,
        )
    return shutil.which("infracost")


def _to_float(value: Any) -> float:
    """Infracost emits costs as JSON strings (or null) — coerce safely."""
    if value is None:
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _to_opt_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def estimate_terraform_cost(
    terraform_files: dict[str, str],
    *,
    binary_path: Optional[str] = None,
    api_key: Optional[str] = None,
    pricing_endpoint: Optional[str] = None,
    usage_yaml: Optional[str] = None,
    usage_profile: str = "",
    compare_to_path: Optional[str] = None,
    save_baseline_path: Optional[str] = None,
    budget_usd: Optional[float] = None,
    top_n_drivers: int = 5,
) -> Optional[IaCCostEstimate]:
    """Estimate the monthly cost of a generated Terraform project.

    `terraform_files` is the `{filename: hcl_content}` mapping produced by
    the iac_generator (`IaCOutput.terraform_files`).  Returns None when
    there is nothing to estimate; otherwise an `IaCCostEstimate` whose
    `available` flag tells callers whether a real number was produced.

    `binary_path` / `api_key` / `pricing_endpoint` override the matching
    environment variables — pass them through from `settings` so values
    that live only in `.env` are honoured.

    Optional FinOps features:
      * `usage_yaml`         — Infracost usage-file contents so usage-based
                               costs are priced instead of assumed 0
                               (see `generate_usage_yaml`). `usage_profile`
                               is just the label recorded on the estimate.
      * `compare_to_path`    — a previous run's breakdown JSON; when present
                               we run `infracost diff` to compute the
                               run-over-run delta.
      * `save_baseline_path` — where to persist THIS run's raw JSON so the
                               next run can diff against it.
      * `budget_usd`         — monthly budget; sets `over_budget` / overage.
      * `top_n_drivers`      — how many top cost-driving resources to surface.
    """
    if not terraform_files:
        return None

    binary = _locate_binary(binary_path)
    if not binary:
        msg = (
            "infracost binary not found — set INFRACOST_BINARY_PATH or add "
            "infracost to PATH to enable generated-infrastructure cost estimates"
        )
        logger.info("[finops] %s", msg)
        return IaCCostEstimate(available=False, error=msg)

    api_key = api_key or os.environ.get("INFRACOST_API_KEY")
    pricing_endpoint = pricing_endpoint or os.environ.get("INFRACOST_PRICING_API_ENDPOINT")
    if not api_key and not pricing_endpoint:
        msg = (
            "INFRACOST_API_KEY is not set — run `infracost auth login` to get "
            "a free Cloud Pricing API key, or set INFRACOST_PRICING_API_ENDPOINT "
            "for a self-hosted pricing API"
        )
        logger.info("[finops] %s", msg)
        return IaCCostEstimate(available=False, error=msg)

    with tempfile.TemporaryDirectory(prefix="infracost-tf-") as tmp_dir:
        wrote_tf = False
        for fname, content in terraform_files.items():
            # Flatten to a basename so a malicious/odd key can't escape the
            # temp dir; infracost reads every *.tf in the directory anyway.
            safe = os.path.basename((fname or "").strip())
            if not safe:
                continue
            with open(os.path.join(tmp_dir, safe), "w", encoding="utf-8") as fh:
                fh.write(content)
            if safe.endswith((".tf", ".tf.json")):
                wrote_tf = True

        if not wrote_tf:
            return IaCCostEstimate(
                available=False,
                error="no .tf files present in the generated Terraform output",
            )

        # Write the usage file (if any) so usage-based resources get priced.
        usage_path = ""
        if usage_yaml:
            usage_path = os.path.join(tmp_dir, "infracost-usage.yml")
            with open(usage_path, "w", encoding="utf-8") as fh:
                fh.write(usage_yaml)

        # `diff` when we have a baseline to compare against, else `breakdown`.
        # Both accept a raw HCL --path and emit the same JSON schema; diff
        # additionally fills in the past/diff totals.
        use_diff = bool(compare_to_path and os.path.isfile(compare_to_path))
        cmd = [
            binary, "diff" if use_diff else "breakdown",
            "--path", tmp_dir,
            "--format", "json",
            "--no-color",
        ]
        if use_diff:
            cmd += ["--compare-to", compare_to_path]
        if usage_path:
            cmd += ["--usage-file", usage_path]
        env = os.environ.copy()
        if api_key:
            env["INFRACOST_API_KEY"] = api_key
        if pricing_endpoint:
            env["INFRACOST_PRICING_API_ENDPOINT"] = pricing_endpoint
        # Keep the run quiet and non-interactive inside the pipeline.
        env.setdefault("INFRACOST_SKIP_UPDATE_CHECK", "true")
        env.setdefault("INFRACOST_NO_COLOR", "true")

        try:
            proc = subprocess.run(
                cmd, env=env,
                capture_output=True, text=True,
                timeout=_INFRACOST_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired:
            msg = f"infracost timed out after {_INFRACOST_TIMEOUT_S}s"
            logger.warning("[finops] %s", msg)
            return IaCCostEstimate(available=False, error=msg)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("[finops] infracost invocation failed: %s", exc)
            return IaCCostEstimate(available=False, error=str(exc))

        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            short = detail[:500] or f"infracost exited with code {proc.returncode}"
            logger.warning("[finops] infracost failed (rc=%s): %s",
                           proc.returncode, short)
            return IaCCostEstimate(available=False, error=short)

        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            logger.warning("[finops] could not parse infracost output: %s", exc)
            return IaCCostEstimate(
                available=False,
                error=f"could not parse infracost output: {exc}",
            )

    # Persist this run's raw JSON so the next run can diff against it.
    if save_baseline_path:
        try:
            os.makedirs(os.path.dirname(save_baseline_path) or ".", exist_ok=True)
            with open(save_baseline_path, "w", encoding="utf-8") as fh:
                fh.write(proc.stdout)
        except OSError as exc:
            logger.warning("[finops] could not save infracost baseline: %s", exc)

    estimate = _parse_breakdown(data)
    estimate.usage_profile = usage_profile
    # Only a real `diff` run carries a meaningful past/delta; plain
    # `breakdown` echoes past==current with a 0 delta, which isn't a diff.
    if not use_diff:
        estimate.has_diff = False
        estimate.past_monthly_cost_usd = None
        estimate.diff_monthly_cost_usd = None
    _apply_guardrail(estimate, budget_usd, top_n_drivers)
    estimate.recommendations = generate_recommendations(estimate.resources)
    estimate.estimated_savings_usd = round(
        sum(r.estimated_savings_usd or 0.0 for r in estimate.recommendations), 2,
    )
    estimate.summary_markdown = render_markdown(estimate)
    return estimate


def _parse_breakdown(data: dict[str, Any]) -> IaCCostEstimate:
    """Map Infracost's JSON breakdown onto our `IaCCostEstimate` schema."""
    resources: list[IaCResourceCost] = []
    diagnostics: list[str] = []
    unsupported_counts: dict[str, int] = {}
    detected = supported = unsupported = no_price = 0

    for project in data.get("projects") or []:
        breakdown = project.get("breakdown") or {}
        for res in breakdown.get("resources") or []:
            components = [
                IaCCostComponent(
                    name=c.get("name", ""),
                    unit=c.get("unit") or "",
                    monthly_quantity=_to_opt_float(c.get("monthlyQuantity")),
                    monthly_cost_usd=_to_float(c.get("monthlyCost")),
                    price_not_found=bool(c.get("priceNotFound", False)),
                )
                for c in (res.get("costComponents") or [])
            ]
            resources.append(IaCResourceCost(
                name=res.get("name", ""),
                resource_type=res.get("resourceType") or "",
                monthly_cost_usd=_to_float(res.get("monthlyCost")),
                hourly_cost_usd=_to_float(res.get("hourlyCost")),
                cost_components=components,
            ))

        # Roll up project-level summary + parse diagnostics.
        summary = project.get("summary") or {}
        detected += int(summary.get("totalDetectedResources") or 0)
        supported += int(summary.get("totalSupportedResources") or 0)
        unsupported += int(summary.get("totalUnsupportedResources") or 0)
        no_price += int(summary.get("totalNoPriceResources") or 0)
        for rtype, count in (summary.get("unsupportedResourceCounts") or {}).items():
            unsupported_counts[rtype] = unsupported_counts.get(rtype, 0) + int(count)

        metadata = project.get("metadata") or {}
        for diag in (metadata.get("errors") or []) + (metadata.get("warnings") or []):
            message = diag.get("message") if isinstance(diag, dict) else str(diag)
            if message:
                diagnostics.append(message)

    # past/diff totals are meaningful only on an actual `diff` run; the
    # estimate_terraform_cost caller decides has_diff (a plain breakdown
    # echoes past==current). We surface the raw values here regardless.
    past = _to_opt_float(data.get("pastTotalMonthlyCost"))
    diff = _to_opt_float(data.get("diffTotalMonthlyCost"))
    has_diff = data.get("diffTotalMonthlyCost") is not None

    return IaCCostEstimate(
        available=True,
        currency=data.get("currency") or "USD",
        total_monthly_cost_usd=_to_float(data.get("totalMonthlyCost")),
        total_hourly_cost_usd=_to_float(data.get("totalHourlyCost")),
        resources=resources,
        total_detected_resources=detected,
        total_supported_resources=supported,
        total_unsupported_resources=unsupported,
        total_no_price_resources=no_price,
        unsupported_resource_counts=unsupported_counts,
        infracost_version=data.get("version") or "",
        diagnostics=diagnostics,
        has_diff=has_diff,
        past_monthly_cost_usd=past,
        diff_monthly_cost_usd=diff,
    )


# ── Budget guardrail ────────────────────────────────────────────────────────

def _apply_guardrail(
    estimate: IaCCostEstimate, budget_usd: Optional[float], top_n: int,
) -> None:
    """Annotate the estimate with budget status and top cost drivers (in place)."""
    # Top cost drivers: most expensive priced resources, highest first.
    drivers = sorted(
        (r for r in estimate.resources if r.monthly_cost_usd > 0),
        key=lambda r: r.monthly_cost_usd, reverse=True,
    )
    estimate.top_cost_drivers = drivers[: max(top_n, 0)]

    if budget_usd and budget_usd > 0:
        estimate.budget_usd = budget_usd
        overage = estimate.total_monthly_cost_usd - budget_usd
        estimate.over_budget = overage > 0
        estimate.budget_overage_usd = round(max(overage, 0.0), 2)


# ── Usage-file generation ───────────────────────────────────────────────────

# Per-tier monthly usage for the most common usage-based resource types across
# AWS / Azure / GCP. Values follow Infracost's bundled "medium ≈ $10/resource"
# convention; small/large scale it down/up. Resource types the generated TF
# doesn't actually contain are simply ignored by Infracost, so over-listing is
# safe. `_USAGE_SCALE` multiplies the medium baseline per tier.
_USAGE_SCALE = {"small": 0.1, "medium": 1.0, "large": 10.0}

_USAGE_MEDIUM: dict[str, dict[str, float]] = {
    # AWS
    "aws_lambda_function":      {"monthly_requests": 1_000_000, "request_duration_ms": 250},
    "aws_nat_gateway":          {"monthly_data_processed_gb": 100},
    "aws_s3_bucket":            {"standard_storage_gb": 100},
    "aws_api_gateway_rest_api": {"monthly_requests": 2_875_000},
    "aws_apigatewayv2_api":     {"monthly_requests": 10_000_000, "request_size_kb": 256},
    "aws_sqs_queue":            {"monthly_requests": 1_000_000},
    "aws_dynamodb_table":       {"monthly_read_request_units": 1_000_000,
                                 "monthly_write_request_units": 1_000_000,
                                 "storage_gb": 25},
    "aws_cloudwatch_log_group": {"monthly_data_ingested_gb": 50,
                                 "storage_gb": 50,
                                 "monthly_data_scanned_gb": 50},
    "aws_kms_key":              {"monthly_requests": 1_000_000},
    "aws_secretsmanager_secret": {"monthly_requests": 100_000},
    # Azure
    "azurerm_function_app":     {"monthly_executions": 1_000_000, "execution_duration_ms": 250},
    "azurerm_storage_account":  {"storage_gb": 100, "monthly_operations": 1_000_000},
    # GCP
    "google_cloudfunctions_function": {"monthly_function_invocations": 1_000_000,
                                       "function_duration_ms": 250},
    "google_storage_bucket":    {"storage_gb": 100, "monthly_class_a_operations": 1_000_000},
}


def generate_usage_yaml(tier: str) -> Optional[str]:
    """Build an Infracost usage-file (as YAML text) for a scale `tier`.

    `tier` ∈ {"small","medium","large"}; anything else returns None (no usage
    file → usage-based costs stay at 0, same as plain `breakdown`). The file
    uses `resource_type_default_usage`, which applies to every resource of
    that type the generated Terraform happens to declare.
    """
    scale = _USAGE_SCALE.get((tier or "").lower())
    if scale is None:
        return None

    lines = [
        "# Auto-generated by the Nephelix FinOps agent from the architecture",
        f"# report's workload signals (tier={tier}). Tunes usage-based costs.",
        "version: 0.1",
        "resource_type_default_usage:",
    ]
    for rtype, params in _USAGE_MEDIUM.items():
        lines.append(f"  {rtype}:")
        for key, base in params.items():
            value = base * scale
            # Keep integers integral; round fractional millisecond-ish values.
            value = int(value) if float(value).is_integer() else round(value, 2)
            lines.append(f"    {key}: {value}")
    return "\n".join(lines) + "\n"


# ── Cost-optimization recommendations (local emulation of Infracost) ────────
#
# Infracost's recommendation rules live server-side in Infracost Cloud and are
# not in the OSS CLI; only the `Policy` result shape is. We reproduce its
# best-known, publicly documented recommendation catalogue here, matching on
# the resource_type + cost-component strings the local `breakdown` already
# emits — so recommendations are produced WITHOUT uploading any resource data.

# ── Instance-family generation/Graviton maps ────────────────────────────────
# AWS EC2: previous-generation → current generation (cheaper + faster).
_AWS_LATEST_GEN = {
    "t2": "t3", "m4": "m5", "m3": "m5", "c4": "c5", "c3": "c5",
    "r4": "r5", "r3": "r5", "i3": "i4i", "m1": "m5", "m2": "r5", "c1": "c5",
    "p2": "p3", "g3": "g4dn",
}
# AWS EC2 x86 → Graviton (ARM) equivalent (~20% cheaper, same perf tier).
_AWS_GRAVITON = {
    "t3": "t4g", "t3a": "t4g", "m5": "m6g", "m5a": "m6g", "m6i": "m6g",
    "c5": "c6g", "c5a": "c6g", "c6i": "c6g", "r5": "r6g", "r5a": "r6g",
    "r6i": "r6g",
}
# AWS RDS instance classes (db.*): previous-gen → current, and x86 → Graviton.
_RDS_LATEST_GEN = {"t2": "t3", "m4": "m5", "m3": "m5", "r4": "r5", "r3": "r5", "m1": "m5"}
_RDS_GRAVITON   = {"t3": "t4g", "m5": "m6g", "m5d": "m6g", "r5": "r6g", "r5d": "r6g"}

# Rough, clearly-approximate savings ratios used for the headline numbers.
_SAVE_GP3      = 0.20   # gp3 vs gp2 storage
_SAVE_IO_GP3   = 0.20   # io1/io2 provisioned-IOPS storage → gp3
_SAVE_LATEST   = 0.15   # current vs previous instance generation
_SAVE_GRAVITON = 0.20   # Graviton vs x86
_SAVE_GCP_GEN  = 0.15   # GCP n1 → e2/n2
_SAVE_PD_BAL   = 0.15   # GCP pd-ssd → pd-balanced
_SAVE_AZ_GEN   = 0.10   # Azure previous-gen VM series → newer

# Matches the last comma-separated token inside "Instance usage (...)" or
# "Database instance (...)" — i.e. the instance type. Handles dotted (AWS
# t3.medium / db.t3.medium), underscored (Azure Standard_D2s_v3) and hyphenated
# (GCP n1-standard-2) forms.
_TYPE_RE = re.compile(r"(?:Instance usage|Database instance) \([^)]*,\s*([^,)]+)\)")


def _instance_type(resource: IaCResourceCost) -> str:
    for c in resource.cost_components:
        m = _TYPE_RE.search(c.name or "")
        if m:
            return m.group(1).strip()
    return ""


def _component_cost(resource: IaCResourceCost, needle: str) -> float:
    return sum(c.monthly_cost_usd for c in resource.cost_components
               if needle in (c.name or ""))


def _rec(**kw) -> IaCCostRecommendation:
    return IaCCostRecommendation(**kw)


def generate_recommendations(
    resources: list[IaCResourceCost],
) -> list[IaCCostRecommendation]:
    """Apply the local recommendation rules to the priced resources.

    Rules are grouped by provider (resource_type prefix) and matched on the
    cost-component strings Infracost's local breakdown emits — so nothing about
    the infrastructure is uploaded anywhere.
    """
    recs: list[IaCCostRecommendation] = []
    for r in resources:
        rt = r.resource_type
        if rt.startswith("aws_"):
            recs += _aws_rules(r)
        elif rt.startswith(("azurerm_", "azure_")):
            recs += _azure_rules(r)
        elif rt.startswith("google_"):
            recs += _gcp_rules(r)

    # Highest-savings first; advisory (no savings number) last.
    recs.sort(key=lambda x: (x.estimated_savings_usd or -1.0), reverse=True)
    return recs


def _aws_rules(r: IaCResourceCost) -> list[IaCCostRecommendation]:
    rt, addr, out = r.resource_type, r.name, []
    is_rds = "db_instance" in rt or "rds_cluster_instance" in rt

    # gp2 → gp3 (EBS and RDS both emit "Storage (general purpose SSD, gp2)").
    gp2 = _component_cost(r, "general purpose SSD, gp2")
    if gp2 > 0:
        what = "RDS" if is_rds else "EBS"
        out.append(_rec(
            id="aws-rds-gp3" if is_rds else "aws-ebs-gp3",
            title=f"Use gp3 storage instead of gp2 ({what})",
            description="gp3 is ~20% cheaper than gp2 at the same capacity and "
                        "decouples IOPS/throughput from volume size.",
            resource_type=rt, address=addr,
            suggested='Set the volume/storage type to "gp3".',
            no_cost=not is_rds,
            current_monthly_cost_usd=round(gp2, 2),
            estimated_savings_usd=round(gp2 * _SAVE_GP3, 2),
        ))

    # Provisioned-IOPS (io1/io2) storage → gp3 where IOPS allow. EBS emits
    # "Provisioned IOPS"; RDS emits "Storage (provisioned IOPS SSD, io1)".
    io = _component_cost(r, "Provisioned IOPS") + _component_cost(r, "provisioned IOPS SSD, io1")
    if io > 0 and ("ebs_volume" in rt or is_rds):
        out.append(_rec(
            id="aws-io-to-gp3",
            title="Consider gp3 instead of provisioned-IOPS (io1/io2)",
            description="gp3 includes 3,000 IOPS / 125 MB/s free and supports up "
                        "to 16,000 IOPS — usually far cheaper than io1/io2 below "
                        "that ceiling.",
            resource_type=rt, address=addr,
            suggested='Switch storage type to "gp3" if the workload needs ≤16,000 IOPS.',
            no_cost=False,
            current_monthly_cost_usd=round(r.monthly_cost_usd, 2),
            estimated_savings_usd=round(io * _SAVE_IO_GP3, 2),
        ))

    # Magnetic (standard) EBS/RDS storage → gp3 (modernise; advisory).
    if _component_cost(r, "Storage (magnetic)") > 0:
        out.append(_rec(
            id="aws-magnetic-to-gp3",
            title="Replace magnetic storage with gp3",
            description="Magnetic (standard) volumes are legacy and slow; gp3 is "
                        "faster and usually cheaper per provisioned GB.",
            resource_type=rt, address=addr,
            suggested='Set the volume type to "gp3".',
            no_cost=False,
            current_monthly_cost_usd=round(r.monthly_cost_usd, 2),
            estimated_savings_usd=None,
        ))

    # Unattached Elastic IP — billed only while not associated.
    eip = _component_cost(r, "IP address (if unused)")
    if eip > 0:
        out.append(_rec(
            id="aws-unused-eip",
            title="Release the unattached Elastic IP",
            description="Elastic IPs are billed while not associated with a "
                        "running instance/ENI.",
            resource_type=rt, address=addr,
            suggested="Associate the EIP with a resource, or release it.",
            no_cost=True,
            current_monthly_cost_usd=round(eip, 2),
            estimated_savings_usd=round(eip, 2),
        ))

    # Instance generation / Graviton (EC2 and RDS).
    itype = _instance_type(r)
    if itype:
        core = itype[3:] if itype.startswith("db.") else itype       # db.t3.medium → t3.medium
        fam  = core.split(".")[0]
        latest  = _RDS_LATEST_GEN if is_rds else _AWS_LATEST_GEN
        grav    = _RDS_GRAVITON   if is_rds else _AWS_GRAVITON
        if fam in latest:
            newer = itype.replace(fam, latest[fam], 1)
            out.append(_rec(
                id="aws-rds-latest-gen" if is_rds else "aws-latest-gen-instance",
                title=f"Upgrade {fam} to the latest generation ({latest[fam]})",
                description=f"{fam} is a previous-generation family; "
                            f"{latest[fam]} is cheaper and faster.",
                resource_type=rt, address=addr,
                suggested=f"Change instance type {itype} → {newer}.",
                no_cost=False,
                current_monthly_cost_usd=round(r.monthly_cost_usd, 2),
                estimated_savings_usd=round(r.monthly_cost_usd * _SAVE_LATEST, 2),
            ))
        elif fam in grav:
            arm = itype.replace(fam, grav[fam], 1)
            out.append(_rec(
                id="aws-rds-graviton" if is_rds else "aws-graviton",
                title=f"Use Graviton (ARM) — {grav[fam]} instead of {fam}",
                description="Graviton (ARM) is typically ~20% cheaper than the "
                            "equivalent x86 family for compatible workloads.",
                resource_type=rt, address=addr,
                suggested=f"Change instance type {itype} → {arm} (verify ARM compatibility).",
                no_cost=False,
                current_monthly_cost_usd=round(r.monthly_cost_usd, 2),
                estimated_savings_usd=round(r.monthly_cost_usd * _SAVE_GRAVITON, 2),
            ))

    # NAT gateway: advisory.
    if rt.endswith("nat_gateway") and r.monthly_cost_usd > 0:
        out.append(_rec(
            id="aws-nat-gateway-review",
            title="Review NAT gateway usage",
            description="NAT gateways bill hourly + per-GB processed. For "
                        "low-traffic private subnets, VPC gateway endpoints "
                        "(S3/DynamoDB) or a single shared NAT can cut cost.",
            resource_type=rt, address=addr,
            suggested="Add VPC endpoints for AWS services, or consolidate NAT gateways.",
            no_cost=False,
            current_monthly_cost_usd=round(r.monthly_cost_usd, 2),
            estimated_savings_usd=None,
        ))
    return out


# Azure VM series with a newer, cheaper successor (vN → v(N+1)).
_AZURE_VM_RE = re.compile(r"_v([1-3])\b")


def _azure_rules(r: IaCResourceCost) -> list[IaCCostRecommendation]:
    rt, addr, out = r.resource_type, r.name, []

    # Premium SSD managed disk → Standard SSD (advisory; perf tradeoff).
    if _component_cost(r, "Storage (P") > 0:
        out.append(_rec(
            id="azure-premium-to-standardssd",
            title="Consider Standard SSD instead of Premium SSD",
            description="Premium SSD (P-tier) costs more than Standard SSD "
                        "(E-tier). For non-latency-critical disks, Standard SSD "
                        "is cheaper.",
            resource_type=rt, address=addr,
            suggested='Set `storage_account_type = "StandardSSD_LRS"` if the '
                      "workload tolerates it.",
            no_cost=False,
            current_monthly_cost_usd=round(r.monthly_cost_usd, 2),
            estimated_savings_usd=None,
        ))

    # Previous-generation VM series (… _v1 / _v2) → newer.
    itype = _instance_type(r)
    m = _AZURE_VM_RE.search(itype)
    if m and m.group(1) in ("1", "2"):
        newer = itype.replace(f"_v{m.group(1)}", f"_v{int(m.group(1)) + 1}")
        out.append(_rec(
            id="azure-vm-latest-gen",
            title=f"Upgrade VM to a newer series ({newer})",
            description=f"{itype} is a previous-generation size; newer series "
                        "offer better price/performance.",
            resource_type=rt, address=addr,
            suggested=f"Change VM size {itype} → {newer}.",
            no_cost=False,
            current_monthly_cost_usd=round(r.monthly_cost_usd, 2),
            estimated_savings_usd=round(r.monthly_cost_usd * _SAVE_AZ_GEN, 2),
        ))
    return out


def _gcp_rules(r: IaCResourceCost) -> list[IaCCostRecommendation]:
    rt, addr, out = r.resource_type, r.name, []

    # n1 machine types → e2 (cheaper general purpose).
    itype = _instance_type(r)
    if itype.startswith("n1-"):
        newer = itype.replace("n1-", "e2-", 1)
        out.append(_rec(
            id="gcp-latest-gen-instance",
            title="Use a newer machine type (e2) instead of n1",
            description="n1 is a previous-generation family; e2 machine types "
                        "are cheaper for general-purpose workloads.",
            resource_type=rt, address=addr,
            suggested=f"Change machine type {itype} → {newer}.",
            no_cost=False,
            current_monthly_cost_usd=round(r.monthly_cost_usd, 2),
            estimated_savings_usd=round(r.monthly_cost_usd * _SAVE_GCP_GEN, 2),
        ))

    # pd-ssd persistent disk → pd-balanced (cheaper, fine for most workloads).
    pd_ssd = _component_cost(r, "SSD provisioned storage (pd-ssd)")
    if pd_ssd > 0:
        out.append(_rec(
            id="gcp-pd-ssd-to-balanced",
            title="Use pd-balanced instead of pd-ssd",
            description="Balanced persistent disks (pd-balanced) cost less than "
                        "pd-ssd and suit most workloads that don't need peak IOPS.",
            resource_type=rt, address=addr,
            suggested='Set disk `type = "pd-balanced"`.',
            no_cost=False,
            current_monthly_cost_usd=round(pd_ssd, 2),
            estimated_savings_usd=round(pd_ssd * _SAVE_PD_BAL, 2),
        ))
    return out


# ── Markdown report ─────────────────────────────────────────────────────────

def _fmt(value: Optional[float], currency: str) -> str:
    return f"{value:,.2f} {currency}" if value is not None else "—"


def render_markdown(estimate: IaCCostEstimate) -> str:
    """Render a compact markdown cost report for a PR comment / the frontend."""
    if not estimate.available:
        return f"### 💸 Infrastructure cost estimate\n\n_Estimate unavailable: {estimate.error}_\n"

    cur = estimate.currency
    lines = ["### 💸 Infrastructure cost estimate", ""]
    lines.append(f"**Projected monthly cost: {_fmt(estimate.total_monthly_cost_usd, cur)}**")

    if estimate.has_diff and estimate.diff_monthly_cost_usd is not None:
        delta = estimate.diff_monthly_cost_usd
        arrow = "🔺" if delta > 0 else ("🔻" if delta < 0 else "▪️")
        sign = "+" if delta > 0 else ""
        lines.append(
            f"{arrow} Change vs previous run: **{sign}{delta:,.2f} {cur}/mo** "
            f"(was {_fmt(estimate.past_monthly_cost_usd, cur)})"
        )

    if estimate.budget_usd:
        if estimate.over_budget:
            lines.append(
                f"🚨 **Over budget** by {_fmt(estimate.budget_overage_usd, cur)} "
                f"(budget {_fmt(estimate.budget_usd, cur)}/mo)"
            )
        else:
            lines.append(f"✅ Within budget ({_fmt(estimate.budget_usd, cur)}/mo)")

    if estimate.usage_profile:
        lines.append(f"_Usage-based costs estimated at **{estimate.usage_profile}** scale._")

    if estimate.top_cost_drivers:
        lines += ["", "| Resource | Type | Monthly |", "|---|---|---|"]
        for r in estimate.top_cost_drivers:
            lines.append(f"| `{r.name}` | {r.resource_type} | {_fmt(r.monthly_cost_usd, cur)} |")

    if estimate.recommendations:
        save = estimate.estimated_savings_usd
        hdr = f"#### 💡 Recommendations ({len(estimate.recommendations)})"
        if save > 0:
            hdr += f" — est. savings up to {_fmt(save, cur)}/mo"
        lines += ["", hdr]
        for rec in estimate.recommendations:
            s = (f" (~{_fmt(rec.estimated_savings_usd, cur)}/mo)"
                 if rec.estimated_savings_usd else "")
            anchor = f"`{rec.address}`" if rec.address else rec.resource_type
            lines.append(f"- **{rec.title}**{s} — {anchor}: {rec.suggested}")

    if estimate.total_unsupported_resources:
        types = ", ".join(sorted(estimate.unsupported_resource_counts)) or "n/a"
        lines += ["", f"> ⚠️ {estimate.total_unsupported_resources} resource(s) "
                      f"not priced by Infracost ({types})."]

    lines += ["", f"<sub>Infracost {estimate.infracost_version} · "
                  f"{estimate.total_supported_resources} priced resource(s)</sub>"]
    return "\n".join(lines) + "\n"
