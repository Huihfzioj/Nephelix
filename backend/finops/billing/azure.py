from __future__ import annotations

import logging
from datetime import date, timedelta

import requests
from azure.identity import ClientSecretCredential

logger = logging.getLogger(__name__)

_ARM    = "https://management.azure.com"
_CM_API = "2023-11-01"


def get_resource_costs(
    client_id: str,
    client_secret: str,
    tenant_id: str,
    subscription_id: str,
) -> dict[str, float]:
    """
    Return actual billed cost per resource (last 30 days) via Azure Cost Management.
    Groups by ResourceId dimension — works with the standard Reader role.
    Returns {resource_id_lower: monthly_cost_usd}.
    """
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
                {"type": "Dimension", "name": "ResourceId"},
            ],
        },
    }

    costs: dict[str, float] = {}
    try:
        r = requests.post(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            json=body,
            timeout=30,
        )
        r.raise_for_status()
        props   = r.json().get("properties", {})
        columns = [c.get("name", "").lower() for c in props.get("columns", [])]

        try:
            cost_idx = columns.index("cost")
        except ValueError:
            cost_idx = 0

        rid_idx = next(
            (
                i for i, c in enumerate(props.get("columns", []))
                if c.get("name", "").lower() == "resourceid"
            ),
            2,
        )

        for row in props.get("rows", []):
            if len(row) <= max(cost_idx, rid_idx):
                continue
            cost        = float(row[cost_idx] or 0)
            resource_id = str(row[rid_idx] or "").strip()
            if cost > 0 and resource_id:
                key = resource_id.lower()
                costs[key] = round(costs.get(key, 0.0) + cost, 4)

    except Exception as exc:
        logger.warning("[billing:azure] resource cost query: %s", exc)

    return costs
