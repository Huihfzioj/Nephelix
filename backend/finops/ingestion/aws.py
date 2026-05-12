from __future__ import annotations

import logging
from datetime import date, timedelta

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from backend.shared.schemas.finops import CostSummary, DailyCost, ServiceCost

logger = logging.getLogger(__name__)


def fetch_aws_costs(
    access_key_id: str,
    secret_access_key: str,
    days: int = 30,
) -> CostSummary:
    end   = date.today()
    start = end - timedelta(days=days)

    try:
        ce = boto3.client(
            "ce",
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            region_name="us-east-1",
        )

        response = ce.get_cost_and_usage(
            TimePeriod={"Start": str(start), "End": str(end)},
            Granularity="DAILY",
            Metrics=["UnblendedCost"],
            GroupBy=[{"Type": "DIMENSION", "Key": "SERVICE"}],
        )
    except (BotoCoreError, ClientError) as exc:
        raise RuntimeError(f"AWS Cost Explorer error: {exc}") from exc

    # --- aggregate by service ---
    service_totals: dict[str, float] = {}
    daily_map: dict[str, float] = {}
    svc_daily: dict[str, dict[str, float]] = {}   # service -> date -> cost

    for period in response.get("ResultsByTime", []):
        day = period["TimePeriod"]["Start"]
        day_total = 0.0
        for group in period.get("Groups", []):
            svc  = group["Keys"][0]
            cost = float(group["Metrics"]["UnblendedCost"]["Amount"])
            service_totals[svc] = service_totals.get(svc, 0.0) + cost
            svc_daily.setdefault(svc, {})[day] = cost
            day_total += cost
        daily_map[day] = daily_map.get(day, 0.0) + day_total

    total = sum(service_totals.values())

    by_service = sorted(
        [
            ServiceCost(service=svc, cost_usd=round(cost, 4),
                        percentage=round(cost / total * 100, 2) if total else 0)
            for svc, cost in service_totals.items()
            if cost > 0
        ],
        key=lambda x: x.cost_usd,
        reverse=True,
    )

    daily_costs = [
        DailyCost(date=d, cost_usd=round(c, 4))
        for d, c in sorted(daily_map.items())
    ]

    # Only keep top 10 services by total cost to keep payload small
    top_svcs = {s.service for s in by_service[:10]}
    daily_by_service = {
        svc: [DailyCost(date=d, cost_usd=round(c, 4)) for d, c in sorted(dates.items())]
        for svc, dates in svc_daily.items()
        if svc in top_svcs and sum(dates.values()) > 0.01
    }

    logger.info("[finops:aws] fetched %d days, total=$%.2f", days, total)
    return CostSummary(
        period_start=str(start),
        period_end=str(end),
        total_cost_usd=round(total, 4),
        by_service=by_service,
        daily_costs=daily_costs,
        daily_by_service=daily_by_service,
    )
