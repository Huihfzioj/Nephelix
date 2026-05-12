from __future__ import annotations

import logging
from datetime import date, timedelta

import requests
from azure.identity import ClientSecretCredential

from backend.shared.schemas.finops import TagCostBreakdown, TagCostEntry

logger = logging.getLogger(__name__)

_ARM    = "https://management.azure.com"
_CM_API = "2023-11-01"


def get_tag_costs(
    client_id: str,
    client_secret: str,
    tenant_id: str,
    subscription_id: str,
    tag_key: str,
) -> TagCostBreakdown:
    cred  = ClientSecretCredential(tenant_id, client_id, client_secret)
    token = cred.get_token(f"{_ARM}/.default").token

    end   = date.today()
    start = end - timedelta(days=30)

    url = (
        f"{_ARM}/subscriptions/{subscription_id}"
        f"/providers/Microsoft.CostManagement/query"
        f"?api-version={_CM_API}"
    )
    body = {
        "type": "ActualCost",
        "timeframe": "Custom",
        "timePeriod": {
            "from": start.strftime("%Y-%m-%dT00:00:00Z"),
            "to":   end.strftime("%Y-%m-%dT23:59:59Z"),
        },
        "dataset": {
            "granularity": "None",
            "aggregation": {
                "totalCost": {"name": "Cost", "function": "Sum"},
            },
            "grouping": [
                {"type": "TagKey", "name": tag_key},
            ],
        },
    }

    entries: dict[str, float] = {}
    untagged = 0.0
    headers  = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    try:
        next_url: str | None = url
        payload: dict | None = body
        while next_url:
            if payload is not None:
                r = requests.post(next_url, headers=headers, json=payload, timeout=30)
            else:
                r = requests.get(next_url, headers=headers, timeout=30)
            r.raise_for_status()
            resp_json = r.json()
            props     = resp_json.get("properties", {})
            columns   = [c.get("name", "").lower() for c in props.get("columns", [])]

            try:
                cost_idx = columns.index("cost")
            except ValueError:
                cost_idx = 0

            tag_idx = next(
                (
                    i for i, c in enumerate(props.get("columns", []))
                    if c.get("name", "").lower() == tag_key.lower()
                ),
                2,
            )

            for row in props.get("rows", []):
                if len(row) <= max(cost_idx, tag_idx):
                    continue
                cost      = float(row[cost_idx] or 0)
                tag_value = str(row[tag_idx] or "").strip()
                if cost < 0:
                    continue
                if not tag_value:
                    untagged += cost
                else:
                    entries[tag_value] = entries.get(tag_value, 0.0) + cost

            next_url = props.get("nextLink") or resp_json.get("nextLink")
            payload  = None  # subsequent pages are GET requests with the nextLink URL

    except Exception as exc:
        logger.warning("[tag_costs:azure] CM query for tag '%s': %s", tag_key, exc)

    total = sum(entries.values()) + untagged
    result_entries = [
        TagCostEntry(
            tag_value=v,
            cost_usd=round(c, 2),
            percentage=round(c / total * 100, 1) if total > 0 else 0.0,
        )
        for v, c in sorted(entries.items(), key=lambda x: x[1], reverse=True)
    ]

    return TagCostBreakdown(
        tag_key=tag_key,
        period_start=str(start),
        period_end=str(end),
        total_cost_usd=round(total, 2),
        entries=result_entries,
        untagged_cost_usd=round(untagged, 2),
    )
