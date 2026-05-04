from __future__ import annotations

import logging
from datetime import date, timedelta

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from backend.shared.schemas.finops import TagCostBreakdown, TagCostEntry

logger = logging.getLogger(__name__)


def get_tag_costs(
    access_key_id: str,
    secret_access_key: str,
    tag_key: str,
) -> TagCostBreakdown:
    ce = boto3.client(
        "ce",
        aws_access_key_id=access_key_id,
        aws_secret_access_key=secret_access_key,
        region_name="us-east-1",
    )
    end   = date.today()
    start = end - timedelta(days=30)

    entries: dict[str, float] = {}
    untagged = 0.0

    try:
        token = None
        while True:
            kwargs: dict = dict(
                TimePeriod={"Start": str(start), "End": str(end)},
                Granularity="MONTHLY",
                GroupBy=[{"Type": "TAG", "Key": tag_key}],
                Metrics=["UnblendedCost"],
            )
            if token:
                kwargs["NextPageToken"] = token
            resp = ce.get_cost_and_usage(**kwargs)

            for period in resp.get("ResultsByTime", []):
                for group in period.get("Groups", []):
                    raw_key = group["Keys"][0]
                    cost    = float(group["Metrics"]["UnblendedCost"]["Amount"])
                    if cost <= 0:
                        continue
                    # Cost Explorer returns "TagKey$TagValue"; empty after $ = untagged
                    tag_val = raw_key.split("$", 1)[-1] if "$" in raw_key else raw_key
                    if not tag_val:
                        untagged += cost
                    else:
                        entries[tag_val] = entries.get(tag_val, 0.0) + cost

            token = resp.get("NextPageToken")
            if not token:
                break

    except (BotoCoreError, ClientError) as exc:
        logger.warning("[tag_costs:aws] CE query for tag '%s': %s", tag_key, exc)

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
