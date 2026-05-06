from __future__ import annotations

import logging
from datetime import date, timedelta

import requests
from azure.identity import ClientSecretCredential

from backend.shared.schemas.finops import CostSummary, DailyCost, ServiceCost

logger = logging.getLogger(__name__)

_CM_API = "https://management.azure.com"
_CM_VER = "2023-11-01"


def fetch_azure_costs(
    client_id: str,
    client_secret: str,
    tenant_id: str,
    subscription_id: str,
    days: int = 30,
) -> CostSummary:
    end   = date.today()
    start = end - timedelta(days=days)

    credential = ClientSecretCredential(tenant_id, client_id, client_secret)
    token = credential.get_token(f"{_CM_API}/.default").token

    url = (
        f"{_CM_API}/subscriptions/{subscription_id}"
        f"/providers/Microsoft.CostManagement/query?api-version={_CM_VER}"
    )
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    payload = {
        "type": "ActualCost",
        "timeframe": "Custom",
        "timePeriod": {
            "from": f"{start}T00:00:00Z",
            "to":   f"{end}T23:59:59Z",
        },
        "dataSet": {
            "granularity": "Daily",
            "aggregation": {
                "totalCost": {"name": "Cost", "function": "Sum"}
            },
            "grouping": [
                {"type": "Dimension", "name": "ServiceName"},
                {"type": "Dimension", "name": "ResourceLocation"},
            ],
        },
    }

    resp = requests.post(url, headers=headers, json=payload, timeout=30)
    if resp.status_code == 404:
        raise RuntimeError(
            "Azure Cost Management query returned 404 — ensure the subscription has "
            "Cost Management enabled and the service principal has Cost Management Reader role."
        )
    resp.raise_for_status()
    data = resp.json()

    # columns are dynamic; find their indices
    columns = [c["name"] for c in data["properties"]["columns"]]
    try:
        idx_cost     = columns.index("Cost")
        idx_service  = columns.index("ServiceName")
        idx_location = columns.index("ResourceLocation")
        idx_date     = columns.index("UsageDate")
    except ValueError as exc:
        raise RuntimeError(f"Unexpected Azure response columns {columns}: {exc}") from exc

    service_totals: dict[str, float] = {}
    region_totals:  dict[str, float] = {}
    daily_map:      dict[str, float] = {}
    svc_daily:      dict[str, dict[str, float]] = {}   # service -> date -> cost

    for row in data["properties"]["rows"]:
        cost     = float(row[idx_cost])
        service  = str(row[idx_service])
        region   = str(row[idx_location])
        raw_date = str(row[idx_date])          # "20240101" or "2024-01-01"
        day      = raw_date[:4] + "-" + raw_date[4:6] + "-" + raw_date[6:8] if len(raw_date) == 8 else raw_date[:10]

        service_totals[service] = service_totals.get(service, 0.0) + cost
        region_totals[region]   = region_totals.get(region, 0.0) + cost
        daily_map[day]          = daily_map.get(day, 0.0) + cost
        svc_daily.setdefault(service, {})[day] = svc_daily.get(service, {}).get(day, 0.0) + cost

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

    top_svcs = {s.service for s in by_service[:10]}
    daily_by_service = {
        svc: [DailyCost(date=d, cost_usd=round(c, 4)) for d, c in sorted(dates.items())]
        for svc, dates in svc_daily.items()
        if svc in top_svcs and sum(dates.values()) > 0.01
    }

    logger.info("[finops:azure] fetched %d days, total=$%.2f", days, total)
    return CostSummary(
        period_start=str(start),
        period_end=str(end),
        total_cost_usd=round(total, 4),
        by_service=by_service,
        by_region={r: round(c, 4) for r, c in region_totals.items()},
        daily_costs=daily_costs,
        daily_by_service=daily_by_service,
    )
