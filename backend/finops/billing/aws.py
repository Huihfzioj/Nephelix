from __future__ import annotations

import logging
from datetime import date, timedelta

import boto3
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger(__name__)


def get_resource_costs(
    access_key_id: str,
    secret_access_key: str,
) -> dict[str, float]:
    """
    Return actual billed cost per resource (last 30 days) via AWS Cost Explorer.

    Requires the "Cost Explorer resource-level data" feature to be enabled in the
    account (Settings → Cost Explorer → Resource-level data at hourly granularity).
    If not enabled the API call succeeds but returns zero rows — callers should
    treat an empty result as "data not available" and not treat it as $0.
    """
    ce = boto3.client(
        "ce",
        aws_access_key_id=access_key_id,
        aws_secret_access_key=secret_access_key,
        region_name="us-east-1",
    )
    end   = date.today()
    start = end - timedelta(days=30)

    costs: dict[str, float] = {}
    try:
        token = None
        while True:
            kwargs: dict = dict(
                TimePeriod={"Start": str(start), "End": str(end)},
                Granularity="MONTHLY",
                GroupBy=[{"Type": "DIMENSION", "Key": "RESOURCE_ID"}],
                Metrics=["UnblendedCost"],
            )
            if token:
                kwargs["NextPageToken"] = token
            resp = ce.get_cost_and_usage(**kwargs)

            for period in resp.get("ResultsByTime", []):
                for group in period.get("Groups", []):
                    resource_id = group["Keys"][0]
                    cost = float(group["Metrics"]["UnblendedCost"]["Amount"])
                    if cost > 0 and resource_id:
                        key = resource_id.lower()
                        costs[key] = round(costs.get(key, 0.0) + cost, 4)

            token = resp.get("NextPageToken")
            if not token:
                break

    except (BotoCoreError, ClientError) as exc:
        logger.warning("[billing:aws] resource cost query: %s", exc)

    return costs
