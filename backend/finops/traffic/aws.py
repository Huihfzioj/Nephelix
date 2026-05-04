from __future__ import annotations

import logging
import re
from datetime import date, timedelta

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from backend.shared.schemas.finops import CostRecommendation, TrafficAnalysis, TrafficFlow

logger = logging.getLogger(__name__)

# AWS short region code → full region name
# Derived from the prefix embedded in Cost Explorer USAGE_TYPE strings.
_REGION_CODES: dict[str, str] = {
    "USE1": "us-east-1",   "USE2": "us-east-2",
    "USW1": "us-west-1",   "USW2": "us-west-2",
    "CAN1": "ca-central-1",
    "EUC1": "eu-central-1", "EUC2": "eu-central-2",
    "EUW1": "eu-west-1",   "EUW2": "eu-west-2",   "EUW3": "eu-west-3",
    "EUS1": "eu-south-1",  "EUS2": "eu-south-2",
    "EUN1": "eu-north-1",
    "APS1": "ap-southeast-1", "APS2": "ap-southeast-2", "APS3": "ap-southeast-3",
    "APS4": "ap-southeast-4",
    "APN1": "ap-northeast-1", "APN2": "ap-northeast-2", "APN3": "ap-northeast-3",
    "APS5": "ap-south-1",  "APS6": "ap-south-2",
    "SAE1": "sa-east-1",
    "MES1": "me-south-1",  "MEC1": "me-central-1",
    "AFR1": "af-south-1",
    "ILW1": "il-central-1",
}

# Patterns to detect and skip inbound / internal transfer (we only count costs on outbound)
_INTERNET_OUT   = re.compile(r'^(?:([A-Z0-9]+)-)?DataTransfer-Out-Bytes$')
_CROSS_REGION   = re.compile(r'^([A-Z0-9]+)-([A-Z0-9]+)-AWS-Out-Bytes$')
_CLOUDFRONT_OUT = re.compile(r'^([A-Z0-9]+)-DataTransfer-Out-Bytes$')  # already caught above


def analyze_traffic(access_key_id: str, secret_access_key: str) -> TrafficAnalysis:
    ce = boto3.client(
        "ce",
        aws_access_key_id=access_key_id,
        aws_secret_access_key=secret_access_key,
        region_name="us-east-1",
    )
    end   = date.today()
    start = end - timedelta(days=30)

    flows: list[TrafficFlow] = []
    total_egress = 0.0
    total_cross  = 0.0

    try:
        paginator_token = None
        while True:
            kwargs: dict = dict(
                TimePeriod={"Start": str(start), "End": str(end)},
                Granularity="MONTHLY",
                GroupBy=[{"Type": "DIMENSION", "Key": "USAGE_TYPE"}],
                Metrics=["UnblendedCost", "UsageQuantity"],
            )
            if paginator_token:
                kwargs["NextPageToken"] = paginator_token

            resp = ce.get_cost_and_usage(**kwargs)

            for period in resp.get("ResultsByTime", []):
                for group in period.get("Groups", []):
                    usage_type = group["Keys"][0]
                    # Pre-filter: only look at data-transfer usage types
                    if "DataTransfer" not in usage_type and "AWS-Out" not in usage_type:
                        continue
                    cost = float(group["Metrics"]["UnblendedCost"]["Amount"])
                    qty  = float(group["Metrics"]["UsageQuantity"]["Amount"])
                    if cost <= 0:
                        continue
                    flow = _parse(usage_type, cost, qty)
                    if flow is None:
                        continue
                    flows.append(flow)
                    if flow.transfer_type == "egress_internet":
                        total_egress += cost
                    else:
                        total_cross  += cost

            paginator_token = resp.get("NextPageToken")
            if not paginator_token:
                break

    except (BotoCoreError, ClientError) as exc:
        logger.warning("[traffic:aws] CE query: %s", exc)

    flows.sort(key=lambda f: f.cost_usd, reverse=True)

    return TrafficAnalysis(
        total_egress_cost_usd=round(total_egress, 2),
        total_cross_region_cost_usd=round(total_cross, 2),
        top_flows=flows[:25],
    )


def get_traffic_recommendations(analysis: TrafficAnalysis) -> list[CostRecommendation]:
    """Generate CostRecommendation items from a TrafficAnalysis."""
    recs: list[CostRecommendation] = []

    if analysis.total_egress_cost_usd >= 50:
        recs.append(CostRecommendation(
            type="traffic_cdn",
            title=f"High internet egress ${analysis.total_egress_cost_usd:.0f}/mo — use CloudFront CDN",
            service="Data Transfer",
            current_monthly_cost_usd=round(analysis.total_egress_cost_usd, 2),
            estimated_savings_usd=round(analysis.total_egress_cost_usd * 0.55, 2),
            confidence="medium",
            action=(
                "A CDN (CloudFront) serves cached objects directly to end-users, cutting origin egress "
                "by 50–70%. Enable CloudFront in front of S3 buckets and API origins."
            ),
            details={"total_egress_usd": analysis.total_egress_cost_usd},
        ))

    if analysis.total_cross_region_cost_usd >= 20:
        # Find the most expensive cross-region flow
        cross_flows = [f for f in analysis.top_flows if f.transfer_type == "cross_region"]
        top_src = cross_flows[0].source_region if cross_flows else "multiple regions"
        recs.append(CostRecommendation(
            type="traffic_colocation",
            title=f"Cross-region transfer ${analysis.total_cross_region_cost_usd:.0f}/mo — co-locate resources",
            service="Data Transfer",
            current_monthly_cost_usd=round(analysis.total_cross_region_cost_usd, 2),
            estimated_savings_usd=round(analysis.total_cross_region_cost_usd * 0.8, 2),
            confidence="medium",
            action=(
                f"Resources in {top_src} are sending data cross-region. Move consumers to the same "
                "region as the data source, or use S3 Transfer Acceleration / VPC peering to reduce costs."
            ),
            details={"total_cross_region_usd": analysis.total_cross_region_cost_usd},
        ))

    # S3 Transfer Acceleration hint for high single-region egress
    for flow in analysis.top_flows[:5]:
        if flow.transfer_type == "egress_internet" and flow.cost_usd >= 30:
            recs.append(CostRecommendation(
                type="traffic_s3_acceleration",
                title=f"High egress from {flow.source_region} (${flow.cost_usd:.0f}) — S3 Transfer Acceleration",
                service="S3",
                current_monthly_cost_usd=round(flow.cost_usd, 2),
                estimated_savings_usd=round(flow.cost_usd * 0.3, 2),
                confidence="low",
                action=(
                    "Enable S3 Transfer Acceleration for buckets with high outbound transfer. "
                    "For large-scale transfers, consider AWS Direct Connect to avoid per-GB egress fees."
                ),
                details={"source_region": flow.source_region, "usage_gb": flow.usage_gb},
            ))
            break

    return recs


def _decode_region(code: str) -> str:
    return _REGION_CODES.get(code, code)


def _parse(usage_type: str, cost: float, qty: float) -> TrafficFlow | None:
    """
    Parse a Cost Explorer USAGE_TYPE string into a TrafficFlow.

    Patterns handled:
      DataTransfer-Out-Bytes                    → internet egress from us-east-1
      {SRC}-DataTransfer-Out-Bytes              → internet egress from {SRC}
      {SRC}-{DST}-AWS-Out-Bytes                 → cross-region outbound {SRC}→{DST}
    """
    # ── Internet egress ────────────────────────────────────────────────────
    m = _INTERNET_OUT.match(usage_type)
    if m:
        src_code = m.group(1)
        src = _decode_region(src_code) if src_code else "us-east-1"
        return TrafficFlow(
            source_region=src,
            destination="Internet",
            transfer_type="egress_internet",
            cost_usd=round(cost, 4),
            usage_gb=round(qty, 3),
        )

    # ── Cross-region outbound ──────────────────────────────────────────────
    m = _CROSS_REGION.match(usage_type)
    if m:
        src = _decode_region(m.group(1))
        dst = _decode_region(m.group(2))
        return TrafficFlow(
            source_region=src,
            destination=dst,
            transfer_type="cross_region",
            cost_usd=round(cost, 4),
            usage_gb=round(qty, 3),
        )

    return None
