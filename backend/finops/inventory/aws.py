from __future__ import annotations

import logging

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from backend.shared.schemas.finops import OrphanedResource, TagCoverage

logger = logging.getLogger(__name__)

# rough on-demand pricing (us-east-1) for unattached volumes
_GP2_PRICE_PER_GB  = 0.10   # $/GB/month
_GP3_PRICE_PER_GB  = 0.08
_EIP_PRICE_PER_HOUR = 0.005  # when unassociated


def detect_orphans_aws(access_key_id: str, secret_access_key: str) -> list[OrphanedResource]:
    orphans: list[OrphanedResource] = []
    regions = _get_regions(access_key_id, secret_access_key)

    for region in regions:
        ec2 = boto3.client(
            "ec2",
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            region_name=region,
        )

        # ── unattached EBS volumes ────────────────────────────────────────
        try:
            pager = ec2.get_paginator("describe_volumes")
            for page in pager.paginate(Filters=[{"Name": "status", "Values": ["available"]}]):
                for vol in page["Volumes"]:
                    size     = vol.get("Size", 0)
                    vol_type = vol.get("VolumeType", "gp2")
                    rate     = _GP3_PRICE_PER_GB if vol_type == "gp3" else _GP2_PRICE_PER_GB
                    monthly  = round(size * rate, 2)
                    name     = _tag(vol, "Name") or vol["VolumeId"]
                    orphans.append(OrphanedResource(
                        resource_id=vol["VolumeId"],
                        resource_type="volume",
                        name=name,
                        region=region,
                        estimated_monthly_cost_usd=monthly,
                        reason="EBS volume not attached to any instance",
                        details={"size_gb": size, "volume_type": vol_type},
                    ))
        except (BotoCoreError, ClientError) as exc:
            logger.warning("[inventory:aws:%s] volumes: %s", region, exc)

        # ── unassociated Elastic IPs ──────────────────────────────────────
        try:
            for addr in ec2.describe_addresses()["Addresses"]:
                if "InstanceId" not in addr and "NetworkInterfaceId" not in addr:
                    monthly = round(_EIP_PRICE_PER_HOUR * 24 * 30, 2)
                    orphans.append(OrphanedResource(
                        resource_id=addr.get("AllocationId", addr.get("PublicIp", "")),
                        resource_type="ip",
                        name=addr.get("PublicIp", "unknown"),
                        region=region,
                        estimated_monthly_cost_usd=monthly,
                        reason="Elastic IP not associated with any instance",
                        details={"public_ip": addr.get("PublicIp", "")},
                    ))
        except (BotoCoreError, ClientError) as exc:
            logger.warning("[inventory:aws:%s] EIPs: %s", region, exc)

        # ── stopped instances (still billed for EBS) ──────────────────────
        try:
            pager = ec2.get_paginator("describe_instances")
            for page in pager.paginate(
                Filters=[{"Name": "instance-state-name", "Values": ["stopped"]}]
            ):
                for res in page["Reservations"]:
                    for inst in res["Instances"]:
                        name = _tag(inst, "Name") or inst["InstanceId"]
                        orphans.append(OrphanedResource(
                            resource_id=inst["InstanceId"],
                            resource_type="stopped_instance",
                            name=name,
                            region=region,
                            estimated_monthly_cost_usd=0.0,
                            reason="Instance stopped — attached EBS volumes are still billed",
                            details={
                                "instance_type": inst.get("InstanceType", ""),
                                "launch_time": str(inst.get("LaunchTime", "")),
                            },
                        ))
        except (BotoCoreError, ClientError) as exc:
            logger.warning("[inventory:aws:%s] stopped instances: %s", region, exc)

    return orphans


def get_tag_coverage_aws(access_key_id: str, secret_access_key: str) -> TagCoverage:
    ec2 = boto3.client(
        "ec2",
        aws_access_key_id=access_key_id,
        aws_secret_access_key=secret_access_key,
        region_name="us-east-1",
    )
    total = 0
    tagged = 0
    untagged_sample: list[str] = []

    try:
        pager = ec2.get_paginator("describe_instances")
        for page in pager.paginate():
            for res in page["Reservations"]:
                for inst in res["Instances"]:
                    total += 1
                    if inst.get("Tags"):
                        tagged += 1
                    elif len(untagged_sample) < 10:
                        untagged_sample.append(inst["InstanceId"])
    except (BotoCoreError, ClientError) as exc:
        logger.warning("[inventory:aws] tag coverage: %s", exc)

    return TagCoverage(
        total_resources=total,
        tagged_resources=tagged,
        coverage_pct=round(tagged / total * 100, 1) if total else 100.0,
        untagged_sample=untagged_sample,
    )


def _get_regions(access_key_id: str, secret_access_key: str) -> list[str]:
    try:
        ec2 = boto3.client(
            "ec2",
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            region_name="us-east-1",
        )
        return [r["RegionName"] for r in ec2.describe_regions()["Regions"]]
    except Exception:
        return ["us-east-1", "eu-west-1", "ap-southeast-1"]


def _tag(resource: dict, key: str) -> str:
    return next((t["Value"] for t in resource.get("Tags", []) if t["Key"] == key), "")
