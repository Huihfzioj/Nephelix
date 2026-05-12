from __future__ import annotations

import statistics
from datetime import date, timedelta
from typing import Optional

from backend.shared.schemas.finops import (
    AnomalyDay, CostComparison, CostForecast, CostRecommendation, CostSummary,
    ServiceAnomaly,
)

_TRANSFER_KEYWORDS = {"bandwidth", "data transfer", "egress", "network transfer", "content delivery"}


def detect_anomaly_days(
    daily_costs: list,
    threshold_pct: float = 50.0,
    lookback_days: int = 7,
) -> list[AnomalyDay]:
    """Flag days whose cost exceeds the rolling mean by threshold_pct %."""
    if len(daily_costs) < 2:
        return []
    costs = [d.cost_usd for d in daily_costs]
    mean  = statistics.mean(costs)
    stdev = statistics.stdev(costs) if len(costs) > 1 else 0

    anomalies = []
    for d in daily_costs:
        if mean <= 0:
            continue
        pct_above = (d.cost_usd - mean) / mean * 100
        if pct_above >= threshold_pct:
            z = round((d.cost_usd - mean) / stdev, 2) if stdev > 1e-9 else 0.0
            anomalies.append(AnomalyDay(date=d.date, cost_usd=d.cost_usd, z_score=z))
    return anomalies


def detect_service_anomalies(
    daily_by_service: dict[str, list],
    threshold_pct: float = 50.0,
) -> list[ServiceAnomaly]:
    """Detect anomalous days per service using the same z-score/deviation algorithm."""
    results: list[ServiceAnomaly] = []
    for svc, daily in daily_by_service.items():
        if len(daily) < 3:
            continue
        anomaly_days = detect_anomaly_days(daily, threshold_pct)
        if not anomaly_days:
            continue
        costs = [d.cost_usd for d in daily]
        mean = statistics.mean(costs)
        for a in anomaly_days:
            deviation_pct = round((a.cost_usd - mean) / mean * 100, 1) if mean > 0 else 0.0
            results.append(ServiceAnomaly(
                service=svc,
                detected_date=a.date,
                actual_cost_usd=a.cost_usd,
                expected_cost_usd=round(mean, 2),
                deviation_pct=deviation_pct,
                z_score=a.z_score,
            ))
    return sorted(results, key=lambda x: x.deviation_pct, reverse=True)


def generate_comparison(summary: CostSummary) -> Optional[CostComparison]:
    """Compare the first half vs second half of the reporting window."""
    daily = summary.daily_costs
    if len(daily) < 6:
        return None
    mid  = len(daily) // 2
    prev = round(sum(d.cost_usd for d in daily[:mid]), 2)
    curr = round(sum(d.cost_usd for d in daily[mid:]), 2)
    if prev == 0:
        return None
    change_pct = round((curr - prev) / prev * 100, 1)
    trend = "up" if change_pct > 5 else "down" if change_pct < -5 else "flat"
    return CostComparison(
        current_period_usd=curr,
        previous_period_usd=prev,
        change_pct=change_pct,
        trend=trend,
    )


def generate_recommendations(
    summary: CostSummary,
    cloud_type: str,
    budget_usd: Optional[float] = None,
) -> list[CostRecommendation]:
    recs: list[CostRecommendation] = []

    total  = summary.total_cost_usd
    daily  = summary.daily_costs
    period = _period_days(summary)

    # ── 1. Budget alert ───────────────────────────────────────────────────
    if budget_usd and budget_usd > 0 and period > 0:
        projected = round(total / period * 30, 2)
        if projected > budget_usd:
            over_pct = round((projected - budget_usd) / budget_usd * 100, 1)
            recs.append(CostRecommendation(
                type="budget_alert",
                title=f"Projected spend ${projected:.0f} exceeds budget ${budget_usd:.0f} by {over_pct}%",
                service="All services",
                current_monthly_cost_usd=projected,
                estimated_savings_usd=round(projected - budget_usd, 2),
                confidence="high",
                action=(
                    f"At the current burn rate you will overspend your ${budget_usd:.0f} monthly budget "
                    f"by roughly ${projected - budget_usd:.0f}. Review the top spenders below and apply "
                    "rightsizing, instance scheduling, or reserved capacity to reduce on-demand costs."
                ),
                details={"budget_usd": budget_usd, "projected_usd": projected, "over_pct": over_pct},
            ))

    if not summary.by_service:
        return recs

    # ── 2. Top spenders ───────────────────────────────────────────────────
    for svc in summary.by_service[:3]:
        if svc.percentage >= 40:
            recs.append(CostRecommendation(
                type="top_spender",
                title=f"{svc.service} accounts for {svc.percentage:.0f}% of total spend",
                service=svc.service,
                current_monthly_cost_usd=round(svc.cost_usd * 30 / period, 2),
                estimated_savings_usd=round(svc.cost_usd * 0.20, 2),
                confidence="medium",
                action=(
                    f"Review {svc.service} usage. Consider reserved capacity or rightsizing — "
                    "a 20% reduction is typically achievable through instance scheduling or "
                    "tier optimisation."
                ),
                details={"share_pct": svc.percentage},
            ))

    # ── 3. Cost spike — week-over-week >30% ───────────────────────────────
    if len(daily) >= 14:
        prev_week = sum(d.cost_usd for d in daily[-14:-7])
        last_week = sum(d.cost_usd for d in daily[-7:])
        if prev_week > 0:
            spike_pct = (last_week - prev_week) / prev_week * 100
            if spike_pct > 30:
                top_svc = summary.by_service[0].service if summary.by_service else "Unknown"
                recs.append(CostRecommendation(
                    type="cost_spike",
                    title=f"Cost spike detected: +{spike_pct:.0f}% week-over-week",
                    service=top_svc,
                    current_monthly_cost_usd=round(last_week * 4.3, 2),
                    estimated_savings_usd=round((last_week - prev_week) * 4.3, 2),
                    confidence="high",
                    action=(
                        "Investigate what changed in the last 7 days. Check for newly provisioned "
                        "resources, autoscaling events, or data transfer spikes."
                    ),
                    details={
                        "prev_week_usd": round(prev_week, 2),
                        "last_week_usd": round(last_week, 2),
                        "change_pct": round(spike_pct, 1),
                    },
                ))

    # ── 4. Idle / near-zero spend on previously active service ────────────
    if len(daily) >= 7:
        recent_total = sum(d.cost_usd for d in daily[-7:])
        older_total  = sum(d.cost_usd for d in daily[:-7])
        older_avg    = older_total / max(len(daily) - 7, 1)
        recent_avg   = recent_total / 7
        if older_avg > 1.0 and recent_avg < older_avg * 0.1:
            recs.append(CostRecommendation(
                type="idle_service",
                title="Spend dropped sharply — possible idle or orphaned resources",
                service=summary.by_service[0].service if summary.by_service else "Unknown",
                current_monthly_cost_usd=round(recent_avg * 30, 2),
                estimated_savings_usd=round(recent_avg * 30, 2),
                confidence="low",
                action=(
                    "Verify that services intended to be running are still active. "
                    "Orphaned resources (stopped VMs, unused disks, idle load balancers) "
                    "may still accrue storage costs."
                ),
                details={
                    "older_daily_avg_usd": round(older_avg, 2),
                    "recent_daily_avg_usd": round(recent_avg, 2),
                },
            ))

    # ── 5. Reserved instance hint — high steady-state compute ─────────────
    compute_keywords = {
        "EC2", "Compute Engine", "Virtual Machines", "App Service",
        "Kubernetes", "ECS", "Cloud Run", "Container",
    }
    compute_spend = sum(
        s.cost_usd for s in summary.by_service
        if any(k.lower() in s.service.lower() for k in compute_keywords)
    )
    monthly_compute = compute_spend * 30 / max(period, 1)
    if monthly_compute > 200:
        recs.append(CostRecommendation(
            type="reserved_hint",
            title=f"High steady-state compute (${monthly_compute:.0f}/mo) — consider reserved capacity",
            service="Compute",
            current_monthly_cost_usd=round(monthly_compute, 2),
            estimated_savings_usd=round(monthly_compute * 0.35, 2),
            confidence="medium",
            action=(
                f"Switch to 1-year reserved instances / committed use on {cloud_type.upper()}. "
                "Typical savings are 30–40% vs on-demand for stable workloads."
            ),
            details={"monthly_compute_usd": round(monthly_compute, 2)},
        ))

    # ── 6. Data transfer / egress costs ───────────────────────────────────
    transfer_spend = sum(
        s.cost_usd for s in summary.by_service
        if any(k in s.service.lower() for k in _TRANSFER_KEYWORDS)
    )
    monthly_transfer = transfer_spend * 30 / max(period, 1)
    if monthly_transfer > 50:
        recs.append(CostRecommendation(
            type="data_transfer",
            title=f"Data transfer costs ~${monthly_transfer:.0f}/mo — consider CDN or co-location",
            service="Data Transfer / Egress",
            current_monthly_cost_usd=round(monthly_transfer, 2),
            estimated_savings_usd=round(monthly_transfer * 0.40, 2),
            confidence="medium",
            action=(
                "High egress charges usually mean consumers are far from your data or you're "
                "missing a CDN layer. Review whether CloudFront/Azure CDN/Cloud CDN could "
                "serve cached content and reduce origin egress by 40–60%."
            ),
            details={"monthly_transfer_usd": round(monthly_transfer, 2)},
        ))

    # ── 7. Region concentration — multi-region but heavily skewed ─────────
    by_region = summary.by_region
    if by_region and len(by_region) > 1:
        region_total = sum(by_region.values()) or 1
        top_region   = max(by_region, key=lambda r: by_region[r])
        top_pct      = by_region[top_region] / region_total * 100
        if top_pct > 80:
            recs.append(CostRecommendation(
                type="region_concentration",
                title=f"{top_pct:.0f}% of spend concentrated in {top_region}",
                service="All regions",
                current_monthly_cost_usd=round(total * 30 / period, 2),
                estimated_savings_usd=0.0,
                confidence="low",
                action=(
                    f"Most spend ({top_pct:.0f}%) is in {top_region} while you have resources in "
                    "other regions. Verify this matches your user geography to avoid unnecessary "
                    "cross-region data transfer costs."
                ),
                details={"top_region": top_region, "top_pct": round(top_pct, 1), "regions": len(by_region)},
            ))

    return recs


def generate_forecast(summary: CostSummary) -> CostForecast:
    daily = summary.daily_costs
    if not daily:
        return CostForecast(
            period="next_30_days", predicted_cost_usd=0.0,
            trend="stable", trend_pct=0.0,
            confidence_low_usd=0.0, confidence_high_usd=0.0,
        )

    costs = [d.cost_usd for d in daily]
    n     = len(costs)
    xs    = list(range(n))
    x_bar = statistics.mean(xs)
    y_bar = statistics.mean(costs)
    ss_xy = sum((x - x_bar) * (y - y_bar) for x, y in zip(xs, costs))
    ss_xx = sum((x - x_bar) ** 2 for x in xs) or 1
    slope = ss_xy / ss_xx

    predicted_daily = max(y_bar + slope * n, 0)
    predicted_30    = round(predicted_daily * 30, 2)
    current_monthly = round(y_bar * 30, 2)
    trend_pct       = (
        (predicted_30 - current_monthly) / current_monthly * 100
        if current_monthly else 0
    )

    trend = "increasing" if trend_pct > 5 else "decreasing" if trend_pct < -5 else "stable"

    return CostForecast(
        period="next_30_days",
        predicted_cost_usd=predicted_30,
        trend=trend,
        trend_pct=round(trend_pct, 1),
        confidence_low_usd=round(predicted_30 * 0.85, 2),
        confidence_high_usd=round(predicted_30 * 1.15, 2),
    )


def _period_days(summary: CostSummary) -> int:
    try:
        s = date.fromisoformat(summary.period_start)
        e = date.fromisoformat(summary.period_end)
        return max((e - s).days, 1)
    except Exception:
        return 30
