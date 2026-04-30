from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date, timedelta

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from backend.shared.schemas.finops import (
    GenerationUpgrade,
    RIBreakevenAnalysis,
    RICoverage,
    RISPAnalysis,
    RIUtilization,
    SavingsPlanGap,
)

logger = logging.getLogger(__name__)

_HOURS_PER_MONTH = 730

# Old generation → recommended newer generation mapping
# (current_family_prefix, new_family_prefix, reason)
_GEN_MAP: dict[str, tuple[str, str]] = {
    "t2": ("t3",  "t3 is up to 30% cheaper with better baseline performance than t2"),
    "m4": ("m6i", "m6i delivers same or better performance at ~15% lower cost than m4"),
    "m5": ("m7i", "m7i (4th Gen Intel Xeon) offers ~10% better performance than m5"),
    "c4": ("c6i", "c6i offers up to 15% better price-performance than c4"),
    "c5": ("c7i", "c7i (4th Gen Intel Xeon) offers better perf-per-dollar than c5"),
    "r4": ("r6i", "r6i offers better performance at equivalent or lower cost than r4"),
    "r5": ("r7i", "r7i (4th Gen Intel Xeon) offers improved memory bandwidth over r5"),
}

# Approximate on-demand prices for generation upgrade savings calculation (us-east-1)
_UPGRADE_PRICES: dict[str, dict[str, float]] = {
    "t2":  {"micro": 0.0116, "small": 0.023, "medium": 0.0464, "large": 0.0928, "xlarge": 0.1856},
    "t3":  {"micro": 0.0104, "small": 0.0208, "medium": 0.0416, "large": 0.0832, "xlarge": 0.1664},
    "m4":  {"large": 0.1, "xlarge": 0.2, "2xlarge": 0.4, "4xlarge": 0.8, "10xlarge": 2.0},
    "m5":  {"large": 0.096, "xlarge": 0.192, "2xlarge": 0.384, "4xlarge": 0.768, "8xlarge": 1.536},
    "m6i": {"large": 0.096, "xlarge": 0.192, "2xlarge": 0.384, "4xlarge": 0.768, "8xlarge": 1.536},
    "m7i": {"large": 0.1008, "xlarge": 0.2016, "2xlarge": 0.4032, "4xlarge": 0.8064},
    "c4":  {"large": 0.1, "xlarge": 0.199, "2xlarge": 0.398, "4xlarge": 0.796},
    "c5":  {"large": 0.085, "xlarge": 0.17, "2xlarge": 0.34, "4xlarge": 0.68},
    "c6i": {"large": 0.085, "xlarge": 0.17, "2xlarge": 0.34, "4xlarge": 0.68},
    "c7i": {"large": 0.08925, "xlarge": 0.1785, "2xlarge": 0.357, "4xlarge": 0.714},
    "r4":  {"large": 0.133, "xlarge": 0.266, "2xlarge": 0.532, "4xlarge": 1.064},
    "r5":  {"large": 0.126, "xlarge": 0.252, "2xlarge": 0.504, "4xlarge": 1.008},
    "r6i": {"large": 0.126, "xlarge": 0.252, "2xlarge": 0.504, "4xlarge": 1.008},
    "r7i": {"large": 0.1323, "xlarge": 0.2646, "2xlarge": 0.5292, "4xlarge": 1.0584},
}


def analyze_risp_aws(access_key_id: str, secret_access_key: str) -> RISPAnalysis:
    ce = boto3.client(
        "ce",
        aws_access_key_id=access_key_id,
        aws_secret_access_key=secret_access_key,
        region_name="us-east-1",
    )

    ri_coverage      = _get_ri_coverage(ce)
    ri_underutilized = _get_ri_utilization(ce)
    ri_breakeven     = _get_ri_recommendations(ce)
    sp_gap           = _get_sp_gap(ce)
    gen_upgrades     = _detect_generation_upgrades(access_key_id, secret_access_key)

    return RISPAnalysis(
        ri_coverage=ri_coverage,
        ri_underutilized=ri_underutilized,
        ri_breakeven=ri_breakeven,
        savings_plan_gap=sp_gap,
        generation_upgrades=gen_upgrades,
    )


# ── RI coverage ───────────────────────────────────────────────────────────

def _get_ri_coverage(ce) -> RICoverage | None:
    end   = date.today()
    start = end - timedelta(days=30)
    try:
        resp  = ce.get_reservation_coverage(
            TimePeriod={"Start": str(start), "End": str(end)},
            Granularity="MONTHLY",
        )
        total = resp.get("Total", {})
        hrs   = total.get("CoverageHours", {})
        cost  = total.get("CoverageCost", {})
        covered_h  = float(hrs.get("ReservedHours", 0))
        od_h       = float(hrs.get("OnDemandHours", 0))
        coverage   = float(hrs.get("CoverageHoursPercentage", 0))
        od_cost    = float(cost.get("OnDemandCost", 0))
        return RICoverage(
            covered_hours=round(covered_h, 1),
            on_demand_hours=round(od_h, 1),
            coverage_pct=round(coverage, 1),
            on_demand_cost_usd=round(od_cost, 2),
        )
    except (BotoCoreError, ClientError) as exc:
        logger.warning("[risp:aws] RI coverage: %s", exc)
    return None


# ── RI utilization (underutilized RIs) ────────────────────────────────────

def _get_ri_utilization(ce) -> list[RIUtilization]:
    end   = date.today()
    start = end - timedelta(days=30)
    result = []
    try:
        resp  = ce.get_reservation_utilization(
            TimePeriod={"Start": str(start), "End": str(end)},
            Granularity="MONTHLY",
        )
        for group in resp.get("UtilizationsByTime", []):
            for g in group.get("Groups", []):
                attrs = g.get("Attributes", {})
                util  = g.get("Utilization", {})
                util_pct    = float(util.get("UtilizationPercentage", 100))
                unused_hrs  = float(util.get("UnusedHours", 0))
                if util_pct >= 80:
                    continue  # not worth flagging
                # Estimate waste: unused_hours * (purchased_hourly_cost / purchased_hours)
                purchased   = float(util.get("PurchasedHours", 1)) or 1
                total_cost  = float(util.get("TotalAmortizedFee", {}).get("Amortized", 0))
                hourly_rate = total_cost / purchased if purchased else 0
                waste       = round(unused_hrs * hourly_rate, 2)
                result.append(RIUtilization(
                    ri_id=attrs.get("reservationARN", attrs.get("subscriptionId", "unknown")),
                    instance_type=attrs.get("instanceType", "unknown"),
                    region=attrs.get("region", "unknown"),
                    utilization_pct=round(util_pct, 1),
                    unused_hours=round(unused_hrs, 1),
                    estimated_waste_usd=waste,
                ))
    except (BotoCoreError, ClientError) as exc:
        logger.warning("[risp:aws] RI utilization: %s", exc)
    return result


# ── RI purchase recommendations (breakeven) ───────────────────────────────

def _get_ri_recommendations(ce) -> list[RIBreakevenAnalysis]:
    result = []
    try:
        resp = ce.get_reservation_purchase_recommendation(
            Service="Amazon EC2",
            TermInYears="ONE_YEAR",
            PaymentOption="NO_UPFRONT",
            LookbackPeriodInDays="THIRTY_DAYS",
        )
        for rec_group in resp.get("Recommendations", []):
            for detail in rec_group.get("RecommendationDetails", []):
                ec2_details = detail.get("InstanceDetails", {}).get("EC2InstanceDetails", {})
                itype       = ec2_details.get("InstanceType", "")
                region      = ec2_details.get("Region", "")
                if not itype:
                    continue
                od_mo   = float(detail.get("EstimatedMonthlyOnDemandCost", 0))
                ri_mo   = float(detail.get("RecurringStandardMonthlyCost", 0))
                savings = float(detail.get("EstimatedMonthlySavingsAmount", 0))
                savings_pct = float(detail.get("EstimatedMonthlySavingsPercentage", 0))
                breakeven   = float(detail.get("EstimatedBreakevenInMonths", 0))
                count       = int(float(detail.get("RecommendedNumberOfInstancesToPurchase", 1)))
                result.append(RIBreakevenAnalysis(
                    instance_type=itype,
                    region=region,
                    on_demand_monthly_usd=round(od_mo, 2),
                    ri_monthly_usd=round(ri_mo, 2),
                    savings_pct=round(savings_pct, 1),
                    breakeven_months=round(breakeven, 1),
                    recommended_count=count,
                ))
    except (BotoCoreError, ClientError) as exc:
        logger.warning("[risp:aws] RI recommendations: %s", exc)
    return result[:10]  # top 10


# ── Savings Plan gap ──────────────────────────────────────────────────────

def _get_sp_gap(ce) -> SavingsPlanGap | None:
    try:
        resp = ce.get_savings_plans_purchase_recommendation(
            SavingsPlansType="COMPUTE_SP",
            TermInYears="ONE_YEAR",
            PaymentOption="NO_UPFRONT",
            LookbackPeriodInDays="THIRTY_DAYS",
        )
        summary = (
            resp
            .get("SavingsPlansPurchaseRecommendation", {})
            .get("SavingsPlansPurchaseRecommendationSummary", {})
        )
        if not summary:
            return None

        # Current commitment: check existing SP utilization
        current_commitment = 0.0
        try:
            end   = date.today()
            start = end - timedelta(days=30)
            sp_util = ce.get_savings_plans_utilization(
                TimePeriod={"Start": str(start), "End": str(end)},
                Granularity="MONTHLY",
            )
            util_total = sp_util.get("Total", {}).get("Utilization", {})
            current_commitment = float(util_total.get("TotalCommitment", 0)) / 30 / 24
        except (BotoCoreError, ClientError):
            pass

        rec_commitment = float(summary.get("HourlyCommitmentToPurchase", 0))
        savings        = float(summary.get("EstimatedSavingsAmount", 0))
        return SavingsPlanGap(
            current_commitment_usd=round(current_commitment, 4),
            recommended_commitment_usd=round(rec_commitment, 4),
            potential_savings_usd=round(savings, 2),
            sp_type="COMPUTE_SP",
        )
    except (BotoCoreError, ClientError) as exc:
        logger.warning("[risp:aws] SP gap: %s", exc)
    return None


# ── Generation upgrade detection ──────────────────────────────────────────

def _detect_generation_upgrades(access_key_id: str, secret_access_key: str) -> list[GenerationUpgrade]:
    """Count running old-gen instances and compute total savings from upgrading."""
    # instance_type → count across all regions
    type_counts: defaultdict[str, int] = defaultdict(int)
    try:
        ec2_us = boto3.client("ec2", aws_access_key_id=access_key_id,
                              aws_secret_access_key=secret_access_key, region_name="us-east-1")
        regions = [r["RegionName"] for r in ec2_us.describe_regions()["Regions"]]
    except Exception:
        regions = ["us-east-1", "eu-west-1", "ap-southeast-1"]

    for region in regions:
        try:
            ec2 = boto3.client("ec2", aws_access_key_id=access_key_id,
                               aws_secret_access_key=secret_access_key, region_name=region)
            pager = ec2.get_paginator("describe_instances")
            for page in pager.paginate(
                Filters=[{"Name": "instance-state-name", "Values": ["running"]}]
            ):
                for res in page["Reservations"]:
                    for inst in res["Instances"]:
                        itype = inst.get("InstanceType", "")
                        type_counts[itype] += 1
        except (BotoCoreError, ClientError):
            pass

    upgrades: list[GenerationUpgrade] = []
    processed: set[str] = set()

    for itype, count in type_counts.items():
        family, _, size = itype.partition(".")
        if family not in _GEN_MAP:
            continue
        new_family, reason = _GEN_MAP[family]
        old_key = f"{family}.{size}"
        if old_key in processed:
            continue
        processed.add(old_key)

        old_prices = _UPGRADE_PRICES.get(family, {})
        new_prices = _UPGRADE_PRICES.get(new_family, {})
        old_hr = old_prices.get(size)
        new_hr = new_prices.get(size)
        if old_hr is None or new_hr is None:
            continue

        old_mo    = round(old_hr * _HOURS_PER_MONTH * count, 2)
        new_mo    = round(new_hr * _HOURS_PER_MONTH * count, 2)
        savings   = round(old_mo - new_mo, 2)
        new_type  = f"{new_family}.{size}"
        upgrades.append(GenerationUpgrade(
            current_type=itype,
            recommended_type=new_type,
            instance_count=count,
            current_monthly_usd=old_mo,
            recommended_monthly_usd=new_mo,
            estimated_savings_usd=savings,
            reason=reason,
        ))

    upgrades.sort(key=lambda g: g.estimated_savings_usd, reverse=True)
    return upgrades
