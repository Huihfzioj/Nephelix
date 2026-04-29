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


class CostComparison(BaseModel):
    current_period_usd: float
    previous_period_usd: float
    change_pct: float
    trend: str  # "up" | "down" | "flat"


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


class FinOpsReport(BaseModel):
    cloud_account_id: str
    cloud_type: str
    account_identifier: str
    summary: CostSummary
    recommendations: list[CostRecommendation] = Field(default_factory=list)
    anomaly_days: list[AnomalyDay] = Field(default_factory=list)
    orphaned_resources: list[OrphanedResource] = Field(default_factory=list)
    tag_coverage: Optional[TagCoverage] = None
    comparison: Optional[CostComparison] = None
    forecast: Optional[CostForecast] = None
    budget_usd: Optional[float] = None
    generated_at: str = Field(default_factory=lambda: datetime.utcnow().isoformat())
    error: Optional[str] = None
