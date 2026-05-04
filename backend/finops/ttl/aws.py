from __future__ import annotations

import logging
from datetime import datetime, timezone

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from backend.shared.schemas.finops import TTLViolation

logger = logging.getLogger(__name__)

_HOURS_PER_MONTH = 730

# Approximate on-demand hourly cost by instance type (subset)
_EC2_HOURLY: dict[str, float] = {
    "t3.micro": 0.0104, "t3.small": 0.0208, "t3.medium": 0.0416, "t3.large": 0.0832,
    "t2.micro": 0.0116, "t2.small": 0.023, "t2.medium": 0.0464, "t2.large": 0.0928,
    "m5.large": 0.096, "m5.xlarge": 0.192, "m5.2xlarge": 0.384,
    "m6i.large": 0.096, "m6i.xlarge": 0.192,
    "c5.large": 0.085, "c5.xlarge": 0.17,
    "r5.large": 0.126, "r5.xlarge": 0.252,
}

_RDS_HOURLY: dict[str, float] = {
    "db.t3.micro": 0.017, "db.t3.small": 0.034, "db.t3.medium": 0.068,
    "db.m5.large": 0.171, "db.m5.xlarge": 0.342,
    "db.r5.large": 0.24, "db.r5.xlarge": 0.48,
}


def scan_ttl_violations(
    access_key_id: str,
    secret_access_key: str,
    policies: list,
) -> list[TTLViolation]:
    if not policies:
        return []

    violations: list[TTLViolation] = []
    regions = _get_regions(access_key_id, secret_access_key)

    for region in regions:
        ec2_policies = [p for p in policies if p.resource_type == "ec2_instance" and p.enabled]
        rds_policies = [p for p in policies if p.resource_type == "rds_instance" and p.enabled]
        vol_policies = [p for p in policies if p.resource_type == "volume" and p.enabled]
        snap_policies = [p for p in policies if p.resource_type == "snapshot" and p.enabled]

        if ec2_policies:
            violations.extend(_scan_ec2(access_key_id, secret_access_key, region, ec2_policies))
        if rds_policies:
            violations.extend(_scan_rds(access_key_id, secret_access_key, region, rds_policies))
        if vol_policies:
            violations.extend(_scan_volumes(access_key_id, secret_access_key, region, vol_policies))
        if snap_policies:
            violations.extend(_scan_snapshots(access_key_id, secret_access_key, region, snap_policies))

    violations.sort(key=lambda v: v.age_hours, reverse=True)
    return violations


def _scan_ec2(key_id: str, secret: str, region: str, policies: list) -> list[TTLViolation]:
    now    = datetime.now(timezone.utc)
    result = []
    try:
        ec2   = boto3.client("ec2", aws_access_key_id=key_id, aws_secret_access_key=secret,
                             region_name=region)
        pager = ec2.get_paginator("describe_instances")
        for page in pager.paginate(Filters=[{"Name": "instance-state-name", "Values": ["running", "stopped"]}]):
            for res in page["Reservations"]:
                for inst in res["Instances"]:
                    launch_time = inst.get("LaunchTime")
                    if not launch_time:
                        continue
                    age_hours = int((now - launch_time).total_seconds() / 3600)
                    name      = _tag(inst, "Name") or inst["InstanceId"]
                    tags      = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
                    itype     = inst.get("InstanceType", "")
                    hourly    = _EC2_HOURLY.get(itype, 0.1)

                    for pol in policies:
                        if age_hours < pol.max_age_hours:
                            continue
                        if pol.tag_filter_key and tags.get(pol.tag_filter_key) != pol.tag_filter_val:
                            continue
                        result.append(TTLViolation(
                            resource_id=inst["InstanceId"],
                            resource_type="ec2_instance",
                            name=name,
                            region=region,
                            age_hours=age_hours,
                            policy_name=pol.name,
                            action=pol.action,
                            estimated_monthly_cost_usd=round(hourly * _HOURS_PER_MONTH, 2),
                            details={"instance_type": itype, "state": inst.get("State", {}).get("Name")},
                        ))
                        break  # one violation per resource (first matching policy)
    except (BotoCoreError, ClientError) as exc:
        logger.warning("[ttl:aws:%s] EC2: %s", region, exc)
    return result


def _scan_rds(key_id: str, secret: str, region: str, policies: list) -> list[TTLViolation]:
    now    = datetime.now(timezone.utc)
    result = []
    try:
        rds   = boto3.client("rds", aws_access_key_id=key_id, aws_secret_access_key=secret,
                             region_name=region)
        pager = rds.get_paginator("describe_db_instances")
        for page in pager.paginate():
            for db in page["DBInstances"]:
                create_time = db.get("InstanceCreateTime")
                if not create_time:
                    continue
                age_hours  = int((now - create_time).total_seconds() / 3600)
                db_id      = db["DBInstanceIdentifier"]
                db_class   = db.get("DBInstanceClass", "")
                hourly     = _RDS_HOURLY.get(db_class, 0.2)
                tags       = {t["Key"]: t["Value"] for t in db.get("TagList", [])}

                for pol in policies:
                    if age_hours < pol.max_age_hours:
                        continue
                    if pol.tag_filter_key and tags.get(pol.tag_filter_key) != pol.tag_filter_val:
                        continue
                    result.append(TTLViolation(
                        resource_id=db_id,
                        resource_type="rds_instance",
                        name=db_id,
                        region=region,
                        age_hours=age_hours,
                        policy_name=pol.name,
                        action=pol.action,
                        estimated_monthly_cost_usd=round(hourly * _HOURS_PER_MONTH, 2),
                        details={"db_class": db_class, "engine": db.get("Engine"),
                                 "status": db.get("DBInstanceStatus")},
                    ))
                    break
    except (BotoCoreError, ClientError) as exc:
        logger.warning("[ttl:aws:%s] RDS: %s", region, exc)
    return result


def _scan_volumes(key_id: str, secret: str, region: str, policies: list) -> list[TTLViolation]:
    now    = datetime.now(timezone.utc)
    result = []
    try:
        ec2   = boto3.client("ec2", aws_access_key_id=key_id, aws_secret_access_key=secret,
                             region_name=region)
        pager = ec2.get_paginator("describe_volumes")
        for page in pager.paginate(Filters=[{"Name": "status", "Values": ["available"]}]):
            for vol in page["Volumes"]:
                create_time = vol.get("CreateTime")
                if not create_time:
                    continue
                age_hours = int((now - create_time).total_seconds() / 3600)
                vol_id    = vol["VolumeId"]
                name      = _tag(vol, "Name") or vol_id
                size_gb   = vol.get("Size", 0)
                monthly   = round(size_gb * 0.1, 2)   # $0.10/GB-month gp2 approx
                tags      = {t["Key"]: t["Value"] for t in vol.get("Tags", [])}

                for pol in policies:
                    if age_hours < pol.max_age_hours:
                        continue
                    if pol.tag_filter_key and tags.get(pol.tag_filter_key) != pol.tag_filter_val:
                        continue
                    result.append(TTLViolation(
                        resource_id=vol_id,
                        resource_type="volume",
                        name=name,
                        region=region,
                        age_hours=age_hours,
                        policy_name=pol.name,
                        action=pol.action,
                        estimated_monthly_cost_usd=monthly,
                        details={"size_gb": size_gb, "volume_type": vol.get("VolumeType"),
                                 "state": vol.get("State")},
                    ))
                    break
    except (BotoCoreError, ClientError) as exc:
        logger.warning("[ttl:aws:%s] volumes: %s", region, exc)
    return result


def _scan_snapshots(key_id: str, secret: str, region: str, policies: list) -> list[TTLViolation]:
    now    = datetime.now(timezone.utc)
    result = []
    try:
        ec2   = boto3.client("ec2", aws_access_key_id=key_id, aws_secret_access_key=secret,
                             region_name=region)
        pager = ec2.get_paginator("describe_snapshots")
        for page in pager.paginate(OwnerIds=["self"]):
            for snap in page["Snapshots"]:
                start_time = snap.get("StartTime")
                if not start_time:
                    continue
                age_hours = int((now - start_time).total_seconds() / 3600)
                snap_id   = snap["SnapshotId"]
                name      = _tag(snap, "Name") or snap_id
                size_gb   = snap.get("VolumeSize", 0)
                monthly   = round(size_gb * 0.05, 2)   # $0.05/GB-month snapshot
                tags      = {t["Key"]: t["Value"] for t in snap.get("Tags", [])}

                for pol in policies:
                    if age_hours < pol.max_age_hours:
                        continue
                    if pol.tag_filter_key and tags.get(pol.tag_filter_key) != pol.tag_filter_val:
                        continue
                    result.append(TTLViolation(
                        resource_id=snap_id,
                        resource_type="snapshot",
                        name=name,
                        region=region,
                        age_hours=age_hours,
                        policy_name=pol.name,
                        action=pol.action,
                        estimated_monthly_cost_usd=monthly,
                        details={"size_gb": size_gb, "description": snap.get("Description", "")[:80]},
                    ))
                    break
    except (BotoCoreError, ClientError) as exc:
        logger.warning("[ttl:aws:%s] snapshots: %s", region, exc)
    return result


def _get_regions(key_id: str, secret: str) -> list[str]:
    try:
        ec2 = boto3.client("ec2", aws_access_key_id=key_id, aws_secret_access_key=secret,
                           region_name="us-east-1")
        return [r["RegionName"] for r in ec2.describe_regions()["Regions"]]
    except Exception:
        return ["us-east-1", "eu-west-1", "ap-southeast-1"]


def _tag(resource: dict, key: str) -> str:
    return next((t["Value"] for t in resource.get("Tags", []) if t["Key"] == key), "")
