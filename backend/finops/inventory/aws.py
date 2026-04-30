from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from backend.shared.schemas.finops import OrphanedResource, TagCoverage

logger = logging.getLogger(__name__)

_GP2_PRICE_PER_GB   = 0.10
_GP3_PRICE_PER_GB   = 0.08
_EIP_PRICE_PER_HOUR = 0.005
_SNAP_PRICE_PER_GB  = 0.05
_ALB_MONTHLY_COST   = 16.43

# OptScale thresholds
_CPU_THRESHOLD_PCT = 5.0
_NET_THRESHOLD_BPS = 1000.0
_DAYS_THRESHOLD    = 7
_SHORT_LIVED_HOURS = 6
_WINDOW_SECS       = _DAYS_THRESHOLD * 86400


def _mk(service: str, access_key_id: str, secret_access_key: str, region: str):
    return boto3.client(
        service,
        aws_access_key_id=access_key_id,
        aws_secret_access_key=secret_access_key,
        region_name=region,
    )


def detect_orphans_aws(access_key_id: str, secret_access_key: str) -> list[OrphanedResource]:
    orphans: list[OrphanedResource] = []
    regions = _get_regions(access_key_id, secret_access_key)

    # Pre-collect AMI IDs referenced by non-terminated instances across all regions
    # (OptScale cross-references images against all discovered instances)
    all_image_ids: set[str] = set()
    for region in regions:
        try:
            ec2 = _mk("ec2", access_key_id, secret_access_key, region)
            pager = ec2.get_paginator("describe_instances")
            for page in pager.paginate(Filters=[
                {"Name": "instance-state-name", "Values": ["running", "stopped", "stopping", "pending"]}
            ]):
                for res in page["Reservations"]:
                    for inst in res["Instances"]:
                        if img := inst.get("ImageId"):
                            all_image_ids.add(img)
        except Exception:
            pass

    for region in regions:
        ec2 = _mk("ec2", access_key_id, secret_access_key, region)
        cw  = _mk("cloudwatch", access_key_id, secret_access_key, region)
        elb = _mk("elbv2", access_key_id, secret_access_key, region)
        ct  = _mk("cloudtrail", access_key_id, secret_access_key, region)

        orphans.extend(_detect_volumes(ec2, region))
        orphans.extend(_detect_eips(ec2, region))
        orphans.extend(_detect_stopped_instances(ec2, region))
        orphans.extend(_detect_abandoned_instances(ec2, cw, region))
        orphans.extend(_detect_obsolete_snapshots(ec2, region))
        orphans.extend(_detect_abandoned_load_balancers(elb, cw, region))
        orphans.extend(_detect_obsolete_amis(ec2, region, all_image_ids))
        orphans.extend(_detect_short_lived_instances(ct, region))

    return orphans


# ── existing checks (refactored into helpers) ─────────────────────────────

def _detect_volumes(ec2, region: str) -> list[OrphanedResource]:
    result = []
    try:
        pager = ec2.get_paginator("describe_volumes")
        for page in pager.paginate(Filters=[{"Name": "status", "Values": ["available"]}]):
            for vol in page["Volumes"]:
                size     = vol.get("Size", 0)
                vol_type = vol.get("VolumeType", "gp2")
                rate     = _GP3_PRICE_PER_GB if vol_type == "gp3" else _GP2_PRICE_PER_GB
                name     = _tag(vol, "Name") or vol["VolumeId"]
                result.append(OrphanedResource(
                    resource_id=vol["VolumeId"],
                    resource_type="volume",
                    name=name,
                    region=region,
                    estimated_monthly_cost_usd=round(size * rate, 2),
                    reason="EBS volume not attached to any instance",
                    details={"size_gb": size, "volume_type": vol_type},
                ))
    except (BotoCoreError, ClientError) as exc:
        logger.warning("[inventory:aws:%s] volumes: %s", region, exc)
    return result


def _detect_eips(ec2, region: str) -> list[OrphanedResource]:
    result = []
    try:
        for addr in ec2.describe_addresses()["Addresses"]:
            if "InstanceId" not in addr and "NetworkInterfaceId" not in addr:
                result.append(OrphanedResource(
                    resource_id=addr.get("AllocationId", addr.get("PublicIp", "")),
                    resource_type="ip",
                    name=addr.get("PublicIp", "unknown"),
                    region=region,
                    estimated_monthly_cost_usd=round(_EIP_PRICE_PER_HOUR * 24 * 30, 2),
                    reason="Elastic IP not associated with any instance",
                    details={"public_ip": addr.get("PublicIp", "")},
                ))
    except (BotoCoreError, ClientError) as exc:
        logger.warning("[inventory:aws:%s] EIPs: %s", region, exc)
    return result


def _detect_stopped_instances(ec2, region: str) -> list[OrphanedResource]:
    """Stopped instances — only flag those stopped > _DAYS_THRESHOLD days (OptScale pattern)."""
    now    = datetime.now(timezone.utc)
    result = []
    try:
        pager = ec2.get_paginator("describe_instances")
        for page in pager.paginate(
            Filters=[{"Name": "instance-state-name", "Values": ["stopped"]}]
        ):
            for res in page["Reservations"]:
                for inst in res["Instances"]:
                    reason = inst.get("StateTransitionReason", "")
                    stopped_since = _parse_stopped_since(reason)
                    if stopped_since is not None:
                        days = (now - stopped_since).days
                        if days < _DAYS_THRESHOLD:
                            continue
                        stop_detail = f"{days} days ago"
                    else:
                        stop_detail = "unknown duration"
                    name = _tag(inst, "Name") or inst["InstanceId"]
                    result.append(OrphanedResource(
                        resource_id=inst["InstanceId"],
                        resource_type="stopped_instance",
                        name=name,
                        region=region,
                        estimated_monthly_cost_usd=0.0,
                        reason=f"Instance stopped {stop_detail} — attached EBS volumes still billed",
                        details={
                            "instance_type": inst.get("InstanceType", ""),
                            "launch_time": str(inst.get("LaunchTime", "")),
                            "state_transition_reason": reason,
                        },
                    ))
    except (BotoCoreError, ClientError) as exc:
        logger.warning("[inventory:aws:%s] stopped instances: %s", region, exc)
    return result


# ── new checks (OptScale parity) ──────────────────────────────────────────

def _detect_abandoned_instances(ec2, cw, region: str) -> list[OrphanedResource]:
    """Running instances with avg CPU < 5% and avg network < 1000 bps for 7+ days."""
    now   = datetime.now(timezone.utc)
    start = now - timedelta(days=_DAYS_THRESHOLD)
    result = []

    try:
        pager = ec2.get_paginator("describe_instances")
        for page in pager.paginate(
            Filters=[{"Name": "instance-state-name", "Values": ["running"]}]
        ):
            for res in page["Reservations"]:
                for inst in res["Instances"]:
                    launch = inst.get("LaunchTime")
                    if not launch or (now - launch).days < _DAYS_THRESHOLD:
                        continue
                    iid  = inst["InstanceId"]
                    dims = [{"Name": "InstanceId", "Value": iid}]
                    try:
                        cpu_pts = cw.get_metric_statistics(
                            Namespace="AWS/EC2", MetricName="CPUUtilization",
                            Dimensions=dims, StartTime=start, EndTime=now,
                            Period=3600, Statistics=["Average"],
                        )["Datapoints"]
                        if not cpu_pts:
                            continue
                        avg_cpu = sum(d["Average"] for d in cpu_pts) / len(cpu_pts)
                        if avg_cpu >= _CPU_THRESHOLD_PCT:
                            continue

                        net_pts = cw.get_metric_statistics(
                            Namespace="AWS/EC2", MetricName="NetworkOut",
                            Dimensions=dims, StartTime=start, EndTime=now,
                            Period=_WINDOW_SECS, Statistics=["Sum"],
                        )["Datapoints"]
                        total_bytes = net_pts[0]["Sum"] if net_pts else 0
                        avg_bps = total_bytes * 8 / _WINDOW_SECS
                        if avg_bps >= _NET_THRESHOLD_BPS:
                            continue

                        name = _tag(inst, "Name") or iid
                        result.append(OrphanedResource(
                            resource_id=iid,
                            resource_type="abandoned_instance",
                            name=name,
                            region=region,
                            estimated_monthly_cost_usd=0.0,
                            reason=(
                                f"Instance idle {_DAYS_THRESHOLD}+ days: "
                                f"avg CPU {avg_cpu:.1f}%, network {avg_bps:.0f} bps"
                            ),
                            details={
                                "instance_type": inst.get("InstanceType", ""),
                                "avg_cpu_pct": round(avg_cpu, 2),
                                "avg_net_bps": round(avg_bps, 2),
                            },
                        ))
                    except (BotoCoreError, ClientError) as exc:
                        logger.debug("[inventory:aws:%s] metrics %s: %s", region, iid, exc)
    except (BotoCoreError, ClientError) as exc:
        logger.warning("[inventory:aws:%s] abandoned instances: %s", region, exc)
    return result


def _detect_obsolete_snapshots(ec2, region: str) -> list[OrphanedResource]:
    """Snapshots owned by this account not referenced by any volume."""
    volume_snap_ids: set[str] = set()
    try:
        pager = ec2.get_paginator("describe_volumes")
        for page in pager.paginate():
            for vol in page["Volumes"]:
                if snap := vol.get("SnapshotId"):
                    volume_snap_ids.add(snap)
    except (BotoCoreError, ClientError) as exc:
        logger.warning("[inventory:aws:%s] volumes for snapshot ref: %s", region, exc)
        return []

    result = []
    try:
        pager = ec2.get_paginator("describe_snapshots")
        for page in pager.paginate(OwnerIds=["self"]):
            for snap in page["Snapshots"]:
                sid = snap["SnapshotId"]
                if sid not in volume_snap_ids:
                    size_gb = snap.get("VolumeSize", 0)
                    name    = _tag(snap, "Name") or snap.get("Description", sid)
                    result.append(OrphanedResource(
                        resource_id=sid,
                        resource_type="obsolete_snapshot",
                        name=name[:128],
                        region=region,
                        estimated_monthly_cost_usd=round(size_gb * _SNAP_PRICE_PER_GB, 2),
                        reason="Snapshot not referenced by any volume",
                        details={
                            "size_gb": size_gb,
                            "start_time": str(snap.get("StartTime", "")),
                        },
                    ))
    except (BotoCoreError, ClientError) as exc:
        logger.warning("[inventory:aws:%s] snapshots: %s", region, exc)
    return result


def _detect_abandoned_load_balancers(elb, cw, region: str) -> list[OrphanedResource]:
    """Load balancers with zero traffic for 7+ days."""
    now   = datetime.now(timezone.utc)
    start = now - timedelta(days=_DAYS_THRESHOLD)
    result = []

    ns_metric = {
        "application": ("AWS/ApplicationELB", "RequestCount"),
        "network":     ("AWS/NetworkELB",     "NewFlowCount"),
        "gateway":     ("AWS/GatewayELB",     "ActiveFlowCount"),
    }

    try:
        pager = elb.get_paginator("describe_load_balancers")
        for page in pager.paginate():
            for lb in page["LoadBalancers"]:
                created = lb.get("CreatedTime")
                if created and (now - created).days < _DAYS_THRESHOLD:
                    continue
                lb_type       = lb.get("Type", "application")
                ns, mname     = ns_metric.get(lb_type, ("AWS/ApplicationELB", "RequestCount"))
                lb_dim        = lb["LoadBalancerArn"].split("loadbalancer/", 1)[-1]
                try:
                    pts = cw.get_metric_statistics(
                        Namespace=ns, MetricName=mname,
                        Dimensions=[{"Name": "LoadBalancer", "Value": lb_dim}],
                        StartTime=start, EndTime=now,
                        Period=_WINDOW_SECS, Statistics=["Sum"],
                    )["Datapoints"]
                    if sum(d["Sum"] for d in pts) == 0:
                        result.append(OrphanedResource(
                            resource_id=lb["LoadBalancerArn"],
                            resource_type="abandoned_load_balancer",
                            name=lb["LoadBalancerName"],
                            region=region,
                            estimated_monthly_cost_usd=_ALB_MONTHLY_COST,
                            reason=f"Load balancer zero {mname} over {_DAYS_THRESHOLD} days",
                            details={
                                "lb_type": lb_type,
                                "dns_name": lb.get("DNSName", ""),
                            },
                        ))
                except (BotoCoreError, ClientError) as exc:
                    logger.debug("[inventory:aws:%s] LB metrics: %s", region, exc)
    except (BotoCoreError, ClientError) as exc:
        logger.warning("[inventory:aws:%s] load balancers: %s", region, exc)
    return result


def _detect_obsolete_amis(ec2, region: str, all_image_ids: set[str]) -> list[OrphanedResource]:
    """Self-owned AMIs not referenced by any non-terminated instance (cross-region check)."""
    result = []
    try:
        pager = ec2.get_paginator("describe_images")
        for page in pager.paginate(Owners=["self"]):
            for img in page["Images"]:
                if img["ImageId"] not in all_image_ids:
                    result.append(OrphanedResource(
                        resource_id=img["ImageId"],
                        resource_type="obsolete_ami",
                        name=img.get("Name", img["ImageId"]),
                        region=region,
                        estimated_monthly_cost_usd=0.0,
                        reason="AMI not referenced by any running or stopped instance",
                        details={
                            "creation_date": img.get("CreationDate", ""),
                            "state": img.get("State", ""),
                        },
                    ))
    except (BotoCoreError, ClientError) as exc:
        logger.warning("[inventory:aws:%s] AMIs: %s", region, exc)
    return result


def _detect_short_lived_instances(ct, region: str) -> list[OrphanedResource]:
    """Instances started and terminated within 6 hours (CloudTrail-based, OptScale pattern)."""
    now   = datetime.now(timezone.utc)
    start = now - timedelta(days=90)

    launched:   dict[str, datetime] = {}
    terminated: dict[str, datetime] = {}

    for event_name in ("RunInstances", "TerminateInstances"):
        try:
            pager = ct.get_paginator("lookup_events")
            for page in pager.paginate(
                LookupAttributes=[{"AttributeKey": "EventName", "AttributeValue": event_name}],
                StartTime=start,
                EndTime=now,
            ):
                for event in page["Events"]:
                    ts = event["EventTime"]
                    for resource in event.get("Resources", []):
                        if resource.get("ResourceType") == "AWS::EC2::Instance":
                            iid = resource["ResourceName"]
                            if event_name == "RunInstances":
                                if iid not in launched or ts < launched[iid]:
                                    launched[iid] = ts
                            else:
                                if iid not in terminated or ts > terminated[iid]:
                                    terminated[iid] = ts
        except (BotoCoreError, ClientError) as exc:
            logger.warning("[inventory:aws:%s] CloudTrail %s: %s", region, event_name, exc)

    result = []
    for iid, term_time in terminated.items():
        if iid not in launched:
            continue
        lifetime_h = (term_time - launched[iid]).total_seconds() / 3600
        if 0 < lifetime_h < _SHORT_LIVED_HOURS:
            result.append(OrphanedResource(
                resource_id=iid,
                resource_type="short_lived_instance",
                name=iid,
                region=region,
                estimated_monthly_cost_usd=0.0,
                reason=f"Instance ran only {lifetime_h:.1f}h — possible misconfiguration or runaway automation",
                details={
                    "launched_at": str(launched[iid]),
                    "terminated_at": str(term_time),
                    "lifetime_hours": round(lifetime_h, 2),
                },
            ))
    return result


# ── tag coverage ──────────────────────────────────────────────────────────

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


# ── helpers ───────────────────────────────────────────────────────────────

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


def _parse_stopped_since(reason: str) -> datetime | None:
    """Parse StateTransitionReason like 'User initiated (2024-01-15 10:30:00 GMT)'."""
    m = re.search(r"\((\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} GMT)\)", reason)
    if m:
        try:
            return datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S GMT").replace(
                tzinfo=timezone.utc
            )
        except ValueError:
            return None
    return None
