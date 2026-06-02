from __future__ import annotations

from datetime import datetime
from typing import Optional
from pydantic import BaseModel, Field


class DailyCost(BaseModel):
    date: str
    cost_usd: float


class ServiceCost(BaseModel):
    service: str
    cost_usd: float
    percentage: float


class AnomalyDay(BaseModel):
    date: str
    cost_usd: float
    z_score: float


class ServiceAnomaly(BaseModel):
    service: str
    detected_date: str
    actual_cost_usd: float
    expected_cost_usd: float
    deviation_pct: float
    z_score: float


class CostComparison(BaseModel):
    current_period_usd: float
    previous_period_usd: float
    change_pct: float
    trend: str  # "up" | "down" | "flat"


class DiscoveredResource(BaseModel):
    """Every resource found in a cloud account, regardless of health status."""
    resource_id: str
    resource_type: str
    name: str
    region: str
    tags: dict[str, str] = Field(default_factory=dict)
    monthly_cost_usd: float = 0.0


class OrphanedResource(BaseModel):
    resource_id: str
    resource_type: str        # "volume" | "ip" | "stopped_instance" | "snapshot"
    name: str
    region: str
    estimated_monthly_cost_usd: float
    reason: str
    details: dict = Field(default_factory=dict)


class TagCoverage(BaseModel):
    total_resources: int
    tagged_resources: int
    coverage_pct: float
    untagged_sample: list[str] = Field(default_factory=list)


class CostSummary(BaseModel):
    period_start: str
    period_end: str
    total_cost_usd: float
    by_service: list[ServiceCost] = Field(default_factory=list)
    by_region: dict[str, float] = Field(default_factory=dict)
    daily_costs: list[DailyCost] = Field(default_factory=list)
    daily_by_service: dict[str, list[DailyCost]] = Field(default_factory=dict)


class CostRecommendation(BaseModel):
    type: str
    title: str
    service: str
    current_monthly_cost_usd: float
    estimated_savings_usd: float
    confidence: str
    action: str
    details: dict = Field(default_factory=dict)


class CostForecast(BaseModel):
    period: str
    predicted_cost_usd: float
    trend: str
    trend_pct: float
    confidence_low_usd: float
    confidence_high_usd: float


class PodCost(BaseModel):
    pod:           str
    namespace:     str
    node:          str
    workload_kind: str   # Deployment | StatefulSet | DaemonSet | Job | standalone
    workload_name: str
    service:       str
    cpu_cost_usd:  float
    mem_cost_usd:  float
    total_cost_usd: float
    cpu_requested_cores: float
    cpu_used_cores:      float
    mem_requested_gb:    float
    mem_used_gb:         float
    cpu_efficiency_pct:  float   # used / requested * 100; -1 if no metrics
    mem_efficiency_pct:  float


class NamespaceCost(BaseModel):
    namespace:      str
    total_cost_usd: float
    cpu_cost_usd:   float
    mem_cost_usd:   float
    pod_count:      int


class NodeCost(BaseModel):
    node:              str
    instance_type:     str
    region:            str
    zone:              str
    cpu_cores:         int
    mem_gb:            float
    total_cost_usd:    float
    cpu_hourly_cost:   float
    mem_hourly_cost:   float


class K8sRightSizingRec(BaseModel):
    pod:              str
    namespace:        str
    workload:         str
    issue:            str   # "over_provisioned_cpu" | "over_provisioned_mem" | "idle"
    cpu_requested:    str
    cpu_recommended:  str
    mem_requested:    str
    mem_recommended:  str
    estimated_savings_usd: float


class K8sSummary(BaseModel):
    cluster_name:         str
    period_days:          int
    total_cost_usd:       float
    cpu_cost_usd:         float
    mem_cost_usd:         float
    node_count:           int
    pod_count:            int
    namespace_count:      int
    metrics_source:       str   # "metrics_server" | "prometheus" | "requests_only"
    by_namespace:         list[NamespaceCost] = Field(default_factory=list)
    by_node:              list[NodeCost]      = Field(default_factory=list)
    top_pods:             list[PodCost]       = Field(default_factory=list)   # top 20 by cost
    right_sizing:         list[K8sRightSizingRec] = Field(default_factory=list)


class RightsizingRecommendation(BaseModel):
    resource_id: str
    resource_type: str          # "ec2" | "rds" | "azure_vm" | "gce"
    name: str
    region: str
    current_type: str
    recommended_type: str
    current_monthly_cost_usd: float
    estimated_monthly_cost_usd: float
    estimated_savings_usd: float
    avg_cpu_pct: float
    avg_memory_pct: Optional[float] = None
    confidence: str             # "high" | "medium"
    reason: str


class RIUtilization(BaseModel):
    ri_id: str
    instance_type: str
    region: str
    utilization_pct: float
    unused_hours: float
    estimated_waste_usd: float


class RICoverage(BaseModel):
    covered_hours: float
    on_demand_hours: float
    coverage_pct: float
    on_demand_cost_usd: float


class RIBreakevenAnalysis(BaseModel):
    instance_type: str
    region: str
    on_demand_monthly_usd: float
    ri_monthly_usd: float
    savings_pct: float
    breakeven_months: float
    recommended_count: int


class SavingsPlanGap(BaseModel):
    current_commitment_usd: float
    recommended_commitment_usd: float
    potential_savings_usd: float
    sp_type: str


class GenerationUpgrade(BaseModel):
    current_type: str
    recommended_type: str
    instance_count: int
    current_monthly_usd: float
    recommended_monthly_usd: float
    estimated_savings_usd: float
    reason: str


class PaymentOptionDetail(BaseModel):
    payment_option: str          # "NO_UPFRONT" | "PARTIAL_UPFRONT" | "ALL_UPFRONT"
    term_years: int              # 1 or 3
    monthly_cost_usd: float
    upfront_cost_usd: float
    effective_hourly_usd: float
    savings_pct: float
    breakeven_months: float


class OfferBreakdown(BaseModel):
    instance_type: str
    region: str
    on_demand_monthly_usd: float
    recommended_count: int
    options: list[PaymentOptionDetail] = Field(default_factory=list)


class RIExpiry(BaseModel):
    ri_id: str
    instance_type: str
    region: str
    instance_count: int
    end_date: str                # ISO date string
    days_remaining: int
    monthly_cost_usd: float


class RISPAnalysis(BaseModel):
    ri_coverage: Optional[RICoverage] = None
    ri_underutilized: list[RIUtilization] = Field(default_factory=list)
    ri_breakeven: list[RIBreakevenAnalysis] = Field(default_factory=list)
    savings_plan_gap: Optional[SavingsPlanGap] = None
    generation_upgrades: list[GenerationUpgrade] = Field(default_factory=list)
    offer_breakdowns: list[OfferBreakdown] = Field(default_factory=list)
    expiring_ris: list[RIExpiry] = Field(default_factory=list)


class DuplicateObject(BaseModel):
    bucket: str
    key: str
    size_bytes: int
    storage_class: str
    last_modified: str


class DuplicateGroup(BaseModel):
    etag: str
    size_bytes: int
    object_count: int
    wasted_bytes: int
    estimated_monthly_waste_usd: float
    objects: list[DuplicateObject]


class DuplicateAnalysis(BaseModel):
    total_duplicate_groups: int
    total_wasted_bytes: int
    estimated_monthly_waste_usd: float
    top_groups: list[DuplicateGroup] = Field(default_factory=list)


class TrafficFlow(BaseModel):
    source_region: str
    destination: str    # region name or "Internet"
    transfer_type: str  # "egress_internet" | "cross_region"
    cost_usd: float
    usage_gb: float


class TrafficAnalysis(BaseModel):
    total_egress_cost_usd: float
    total_cross_region_cost_usd: float
    top_flows: list[TrafficFlow] = Field(default_factory=list)


class GovernanceFinding(BaseModel):
    finding_type: str   # "insecure_sg" | "insecure_nsg" | "insecure_firewall" | "inactive_iam"
    severity: str       # "high" | "medium" | "low"
    resource_id: str
    resource_type: str
    resource_name: str
    region: str
    description: str
    recommendation: str
    details: dict = Field(default_factory=dict)


class TagCostEntry(BaseModel):
    tag_value: str
    cost_usd: float
    percentage: float


class TagCostBreakdown(BaseModel):
    tag_key: str
    period_start: str
    period_end: str
    total_cost_usd: float
    entries: list[TagCostEntry] = Field(default_factory=list)
    untagged_cost_usd: float = 0.0


class TTLViolation(BaseModel):
    resource_id: str
    resource_type: str
    name: str
    region: str
    age_hours: int
    policy_name: str
    action: str
    estimated_monthly_cost_usd: float
    details: dict = Field(default_factory=dict)


class OrgCostSummaryItem(BaseModel):
    account_id: str
    alias: str
    cloud_type: str
    status: str
    last_report_cost_usd: Optional[float]
    last_report_period: Optional[str]


class OrgCostAggregate(BaseModel):
    org_id: str
    total_cost_usd: float
    by_cloud: dict[str, float] = Field(default_factory=dict)
    accounts: list[OrgCostSummaryItem] = Field(default_factory=list)


class IaCCostComponent(BaseModel):
    """One priced line item of a generated Terraform resource (e.g. the
    compute hours of an instance, or the provisioned IOPS of a volume)."""
    name: str
    unit: str = ""
    monthly_quantity: Optional[float] = None
    monthly_cost_usd: float = 0.0
    price_not_found: bool = False


class IaCResourceCost(BaseModel):
    """Estimated monthly cost of a single resource in the generated IaC."""
    name: str                       # Terraform address, e.g. aws_instance.web
    resource_type: str = ""         # e.g. aws_instance
    monthly_cost_usd: float = 0.0
    hourly_cost_usd: float = 0.0
    cost_components: list[IaCCostComponent] = Field(default_factory=list)


class IaCCostRecommendation(BaseModel):
    """A cost-optimization recommendation for the generated infrastructure.

    Field shape mirrors Infracost's `Policy` object (id/title/description/
    resource_type/address/suggested/no_cost/cost) so it reads the same as the
    recommendations Infracost Cloud returns — but it's computed locally by our
    own rules engine from the breakdown, so nothing about the infrastructure
    leaves the host. `no_cost=True` marks changes with negligible cost/effort
    (e.g. an EBS volume-type switch) vs. ones needing validation.
    """
    id: str                                  # e.g. "aws-ebs-gp3"
    title: str
    description: str
    resource_type: str = ""
    address: str = ""                        # Terraform address, e.g. aws_instance.web
    suggested: str = ""                      # the concrete change to make
    no_cost: bool = False
    current_monthly_cost_usd: float = 0.0
    estimated_savings_usd: Optional[float] = None


class IaCCostEstimate(BaseModel):
    """Pre-deployment cost estimate of the Terraform the pipeline generated.

    Produced by running Infracost over `IaCOutput.terraform_files` BEFORE
    anything is provisioned — distinct from the post-deployment billing
    data in `FinOpsReport`.  `available=False` (with `error` set) means the
    estimate could not be produced (infracost binary / API key missing, or
    the HCL failed to parse) — callers should treat it as "no estimate"
    rather than "0 cost".
    """
    available: bool = True
    currency: str = "USD"
    total_monthly_cost_usd: float = 0.0
    total_hourly_cost_usd: float = 0.0
    resources: list[IaCResourceCost] = Field(default_factory=list)
    total_detected_resources: int = 0
    total_supported_resources: int = 0
    total_unsupported_resources: int = 0
    total_no_price_resources: int = 0
    # resource_type -> count, for the resources infracost could not price.
    unsupported_resource_counts: dict[str, int] = Field(default_factory=dict)
    infracost_version: str = ""
    # Project-level parse errors / warnings surfaced by infracost.
    diagnostics: list[str] = Field(default_factory=list)

    # ── Usage-based accuracy ────────────────────────────────────────────
    # Which scale tier ("small" | "medium" | "large") the usage-file was
    # generated for, so usage-based costs (Lambda invocations, S3 requests,
    # NAT GB, data transfer) are priced instead of assumed 0. "" = none.
    usage_profile: str = ""

    # ── Run-over-run cost diff (Infracost `diff` vs a saved baseline) ────
    has_diff: bool = False
    past_monthly_cost_usd: Optional[float] = None     # previous run's total
    diff_monthly_cost_usd: Optional[float] = None     # this run − previous (signed)

    # ── Budget guardrail ────────────────────────────────────────────────
    budget_usd: Optional[float] = None
    over_budget: bool = False
    budget_overage_usd: float = 0.0
    # Most expensive resources, highest first — drives cost recommendations.
    top_cost_drivers: list[IaCResourceCost] = Field(default_factory=list)

    # ── Cost-optimization recommendations (Infracost-style, computed locally) ─
    recommendations: list[IaCCostRecommendation] = Field(default_factory=list)
    estimated_savings_usd: float = 0.0       # sum of recommendation savings

    # ── Human-readable report (markdown) for the PR / frontend ──────────
    summary_markdown: str = ""

    generated_at: str = Field(default_factory=lambda: datetime.utcnow().isoformat())
    error: Optional[str] = None


class FinOpsReport(BaseModel):
    cloud_account_id: str
    cloud_type: str
    account_identifier: str
    summary: CostSummary
    recommendations: list[CostRecommendation] = Field(default_factory=list)
    anomaly_days: list[AnomalyDay] = Field(default_factory=list)
    service_anomalies: list[ServiceAnomaly] = Field(default_factory=list)
    orphaned_resources: list[OrphanedResource] = Field(default_factory=list)
    tag_coverage: Optional[TagCoverage] = None
    comparison: Optional[CostComparison] = None
    forecast: Optional[CostForecast] = None
    budget_usd: Optional[float] = None
    k8s_summary: Optional[K8sSummary] = None
    rightsizing: list[RightsizingRecommendation] = Field(default_factory=list)
    risp_analysis: Optional[RISPAnalysis] = None
    governance_findings: list[GovernanceFinding] = Field(default_factory=list)
    duplicate_analysis: Optional[DuplicateAnalysis] = None
    traffic_analysis: Optional[TrafficAnalysis] = None
    generated_at: str = Field(default_factory=lambda: datetime.utcnow().isoformat())
    error: Optional[str] = None
