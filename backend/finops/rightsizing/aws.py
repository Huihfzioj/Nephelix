from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from backend.shared.schemas.finops import RightsizingRecommendation

logger = logging.getLogger(__name__)

_WINDOW_DAYS     = 14
_WINDOW_SECS     = _WINDOW_DAYS * 86400
_CPU_HIGH_CONF   = 10.0    # avg CPU below this → "high" confidence
_CPU_MED_CONF    = 40.0    # avg CPU below this → "medium" confidence
_HOURS_PER_MONTH = 730

# Per-family ordered size list (smallest → largest)
_EC2_SIZES: dict[str, list[str]] = {
    "t2":  ["nano", "micro", "small", "medium", "large", "xlarge", "2xlarge"],
    "t3":  ["nano", "micro", "small", "medium", "large", "xlarge", "2xlarge"],
    "t3a": ["nano", "micro", "small", "medium", "large", "xlarge", "2xlarge"],
    "t4g": ["nano", "micro", "small", "medium", "large", "xlarge", "2xlarge"],
    "m4":  ["large", "xlarge", "2xlarge", "4xlarge", "10xlarge", "16xlarge"],
    "m5":  ["large", "xlarge", "2xlarge", "4xlarge", "8xlarge", "12xlarge", "16xlarge", "24xlarge"],
    "m5a": ["large", "xlarge", "2xlarge", "4xlarge", "8xlarge", "12xlarge", "16xlarge", "24xlarge"],
    "m6i": ["large", "xlarge", "2xlarge", "4xlarge", "8xlarge", "12xlarge", "16xlarge", "24xlarge", "32xlarge"],
    "m6a": ["large", "xlarge", "2xlarge", "4xlarge", "8xlarge", "12xlarge", "16xlarge", "24xlarge", "48xlarge"],
    "m7i": ["large", "xlarge", "2xlarge", "4xlarge", "8xlarge", "12xlarge", "16xlarge", "24xlarge", "48xlarge"],
    "c4":  ["large", "xlarge", "2xlarge", "4xlarge", "8xlarge", "16xlarge"],
    "c5":  ["large", "xlarge", "2xlarge", "4xlarge", "9xlarge", "12xlarge", "18xlarge", "24xlarge"],
    "c5a": ["large", "xlarge", "2xlarge", "4xlarge", "8xlarge", "12xlarge", "16xlarge", "24xlarge"],
    "c6i": ["large", "xlarge", "2xlarge", "4xlarge", "8xlarge", "12xlarge", "16xlarge", "24xlarge", "32xlarge"],
    "c7i": ["large", "xlarge", "2xlarge", "4xlarge", "8xlarge", "12xlarge", "16xlarge", "24xlarge", "48xlarge"],
    "r4":  ["large", "xlarge", "2xlarge", "4xlarge", "8xlarge", "16xlarge"],
    "r5":  ["large", "xlarge", "2xlarge", "4xlarge", "8xlarge", "12xlarge", "16xlarge", "24xlarge"],
    "r5a": ["large", "xlarge", "2xlarge", "4xlarge", "8xlarge", "12xlarge", "16xlarge", "24xlarge"],
    "r6i": ["large", "xlarge", "2xlarge", "4xlarge", "8xlarge", "12xlarge", "16xlarge", "24xlarge", "32xlarge"],
    "r7i": ["large", "xlarge", "2xlarge", "4xlarge", "8xlarge", "12xlarge", "16xlarge", "24xlarge", "48xlarge"],
}

_RDS_SIZES: dict[str, list[str]] = {
    "db.t3":  ["micro", "small", "medium", "large", "xlarge", "2xlarge"],
    "db.t4g": ["micro", "small", "medium", "large", "xlarge", "2xlarge"],
    "db.m5":  ["large", "xlarge", "2xlarge", "4xlarge", "8xlarge", "12xlarge", "16xlarge", "24xlarge"],
    "db.m6g": ["large", "xlarge", "2xlarge", "4xlarge", "8xlarge", "12xlarge", "16xlarge"],
    "db.m6i": ["large", "xlarge", "2xlarge", "4xlarge", "8xlarge", "12xlarge", "16xlarge", "24xlarge", "32xlarge"],
    "db.r5":  ["large", "xlarge", "2xlarge", "4xlarge", "8xlarge", "12xlarge", "16xlarge", "24xlarge"],
    "db.r6g": ["large", "xlarge", "2xlarge", "4xlarge", "8xlarge", "12xlarge", "16xlarge"],
    "db.r6i": ["large", "xlarge", "2xlarge", "4xlarge", "8xlarge", "12xlarge", "16xlarge", "24xlarge", "32xlarge"],
}

# Approximate on-demand prices (us-east-1, Linux) — $/hr
_EC2_PRICES: dict[str, float] = {
    "t2.nano": 0.0058, "t2.micro": 0.0116, "t2.small": 0.023, "t2.medium": 0.0464,
    "t2.large": 0.0928, "t2.xlarge": 0.1856, "t2.2xlarge": 0.3712,
    "t3.nano": 0.0052, "t3.micro": 0.0104, "t3.small": 0.0208, "t3.medium": 0.0416,
    "t3.large": 0.0832, "t3.xlarge": 0.1664, "t3.2xlarge": 0.3328,
    "t3a.nano": 0.0047, "t3a.micro": 0.0094, "t3a.small": 0.0188, "t3a.medium": 0.0376,
    "t3a.large": 0.0752, "t3a.xlarge": 0.1504, "t3a.2xlarge": 0.3008,
    "m4.large": 0.1, "m4.xlarge": 0.2, "m4.2xlarge": 0.4, "m4.4xlarge": 0.8,
    "m4.10xlarge": 2.0, "m4.16xlarge": 3.2,
    "m5.large": 0.096, "m5.xlarge": 0.192, "m5.2xlarge": 0.384, "m5.4xlarge": 0.768,
    "m5.8xlarge": 1.536, "m5.12xlarge": 2.304, "m5.16xlarge": 3.072, "m5.24xlarge": 4.608,
    "m5a.large": 0.086, "m5a.xlarge": 0.172, "m5a.2xlarge": 0.344, "m5a.4xlarge": 0.688,
    "m5a.8xlarge": 1.376, "m5a.12xlarge": 2.064, "m5a.16xlarge": 2.752, "m5a.24xlarge": 4.128,
    "m6i.large": 0.096, "m6i.xlarge": 0.192, "m6i.2xlarge": 0.384, "m6i.4xlarge": 0.768,
    "m6i.8xlarge": 1.536, "m6i.12xlarge": 2.304, "m6i.16xlarge": 3.072,
    "m6i.24xlarge": 4.608, "m6i.32xlarge": 6.144,
    "m7i.large": 0.1008, "m7i.xlarge": 0.2016, "m7i.2xlarge": 0.4032, "m7i.4xlarge": 0.8064,
    "m7i.8xlarge": 1.6128, "m7i.12xlarge": 2.4192, "m7i.16xlarge": 3.2256, "m7i.24xlarge": 4.8384,
    "c4.large": 0.1, "c4.xlarge": 0.199, "c4.2xlarge": 0.398, "c4.4xlarge": 0.796,
    "c4.8xlarge": 1.591, "c4.16xlarge": 3.182,
    "c5.large": 0.085, "c5.xlarge": 0.17, "c5.2xlarge": 0.34, "c5.4xlarge": 0.68,
    "c5.9xlarge": 1.53, "c5.12xlarge": 2.04, "c5.18xlarge": 3.06, "c5.24xlarge": 4.08,
    "c5a.large": 0.077, "c5a.xlarge": 0.154, "c5a.2xlarge": 0.308, "c5a.4xlarge": 0.616,
    "c5a.8xlarge": 1.232, "c5a.12xlarge": 1.848, "c5a.16xlarge": 2.464, "c5a.24xlarge": 3.696,
    "c6i.large": 0.085, "c6i.xlarge": 0.17, "c6i.2xlarge": 0.34, "c6i.4xlarge": 0.68,
    "c6i.8xlarge": 1.36, "c6i.12xlarge": 2.04, "c6i.16xlarge": 2.72,
    "c6i.24xlarge": 4.08, "c6i.32xlarge": 5.44,
    "c7i.large": 0.08925, "c7i.xlarge": 0.1785, "c7i.2xlarge": 0.357, "c7i.4xlarge": 0.714,
    "c7i.8xlarge": 1.428, "c7i.12xlarge": 2.142, "c7i.16xlarge": 2.856, "c7i.24xlarge": 4.284,
    "r4.large": 0.133, "r4.xlarge": 0.266, "r4.2xlarge": 0.532, "r4.4xlarge": 1.064,
    "r4.8xlarge": 2.128, "r4.16xlarge": 4.256,
    "r5.large": 0.126, "r5.xlarge": 0.252, "r5.2xlarge": 0.504, "r5.4xlarge": 1.008,
    "r5.8xlarge": 2.016, "r5.12xlarge": 3.024, "r5.16xlarge": 4.032, "r5.24xlarge": 6.048,
    "r5a.large": 0.113, "r5a.xlarge": 0.226, "r5a.2xlarge": 0.452, "r5a.4xlarge": 0.904,
    "r5a.8xlarge": 1.808, "r5a.12xlarge": 2.712, "r5a.16xlarge": 3.616, "r5a.24xlarge": 5.424,
    "r6i.large": 0.126, "r6i.xlarge": 0.252, "r6i.2xlarge": 0.504, "r6i.4xlarge": 1.008,
    "r6i.8xlarge": 2.016, "r6i.12xlarge": 3.024, "r6i.16xlarge": 4.032, "r6i.24xlarge": 6.048,
    "r7i.large": 0.1323, "r7i.xlarge": 0.2646, "r7i.2xlarge": 0.5292, "r7i.4xlarge": 1.0584,
    "r7i.8xlarge": 2.1168, "r7i.12xlarge": 3.1752, "r7i.16xlarge": 4.2336, "r7i.24xlarge": 6.3504,
}

_RDS_PRICES: dict[str, float] = {
    "db.t3.micro": 0.017, "db.t3.small": 0.034, "db.t3.medium": 0.068,
    "db.t3.large": 0.136, "db.t3.xlarge": 0.272, "db.t3.2xlarge": 0.544,
    "db.t4g.micro": 0.016, "db.t4g.small": 0.032, "db.t4g.medium": 0.065,
    "db.t4g.large": 0.13, "db.t4g.xlarge": 0.26, "db.t4g.2xlarge": 0.52,
    "db.m5.large": 0.171, "db.m5.xlarge": 0.342, "db.m5.2xlarge": 0.684,
    "db.m5.4xlarge": 1.368, "db.m5.8xlarge": 2.736, "db.m5.12xlarge": 4.104,
    "db.m5.16xlarge": 5.472, "db.m5.24xlarge": 8.208,
    "db.m6g.large": 0.162, "db.m6g.xlarge": 0.325, "db.m6g.2xlarge": 0.65,
    "db.m6g.4xlarge": 1.299, "db.m6g.8xlarge": 2.599, "db.m6g.12xlarge": 3.898, "db.m6g.16xlarge": 5.198,
    "db.m6i.large": 0.171, "db.m6i.xlarge": 0.342, "db.m6i.2xlarge": 0.684,
    "db.m6i.4xlarge": 1.368, "db.m6i.8xlarge": 2.736, "db.m6i.12xlarge": 4.104,
    "db.m6i.16xlarge": 5.472, "db.m6i.24xlarge": 8.208, "db.m6i.32xlarge": 10.944,
    "db.r5.large": 0.24, "db.r5.xlarge": 0.48, "db.r5.2xlarge": 0.96,
    "db.r5.4xlarge": 1.92, "db.r5.8xlarge": 3.84, "db.r5.12xlarge": 5.76,
    "db.r5.16xlarge": 7.68, "db.r5.24xlarge": 11.52,
    "db.r6g.large": 0.228, "db.r6g.xlarge": 0.456, "db.r6g.2xlarge": 0.912,
    "db.r6g.4xlarge": 1.824, "db.r6g.8xlarge": 3.648, "db.r6g.12xlarge": 5.472, "db.r6g.16xlarge": 7.296,
    "db.r6i.large": 0.24, "db.r6i.xlarge": 0.48, "db.r6i.2xlarge": 0.96,
    "db.r6i.4xlarge": 1.92, "db.r6i.8xlarge": 3.84, "db.r6i.12xlarge": 5.76,
    "db.r6i.16xlarge": 7.68, "db.r6i.24xlarge": 11.52, "db.r6i.32xlarge": 15.36,
}

_RDS_RAM_GB: dict[str, float] = {
    "db.t3.micro": 1, "db.t3.small": 2, "db.t3.medium": 4, "db.t3.large": 8,
    "db.t3.xlarge": 16, "db.t3.2xlarge": 32,
    "db.t4g.micro": 1, "db.t4g.small": 2, "db.t4g.medium": 4, "db.t4g.large": 8,
    "db.m5.large": 8, "db.m5.xlarge": 16, "db.m5.2xlarge": 32, "db.m5.4xlarge": 64,
    "db.m5.8xlarge": 128, "db.m5.12xlarge": 192, "db.m5.16xlarge": 256,
    "db.m6g.large": 8, "db.m6g.xlarge": 16, "db.m6g.2xlarge": 32, "db.m6g.4xlarge": 64,
    "db.m6i.large": 8, "db.m6i.xlarge": 16, "db.m6i.2xlarge": 32, "db.m6i.4xlarge": 64,
    "db.r5.large": 16, "db.r5.xlarge": 32, "db.r5.2xlarge": 64, "db.r5.4xlarge": 128,
    "db.r5.8xlarge": 256, "db.r5.12xlarge": 384,
    "db.r6g.large": 16, "db.r6g.xlarge": 32, "db.r6g.2xlarge": 64, "db.r6g.4xlarge": 128,
    "db.r6i.large": 16, "db.r6i.xlarge": 32, "db.r6i.2xlarge": 64, "db.r6i.4xlarge": 128,
}


def rightsize_aws(access_key_id: str, secret_access_key: str) -> list[RightsizingRecommendation]:
    results: list[RightsizingRecommendation] = []
    regions = _get_regions(access_key_id, secret_access_key)
    for region in regions:
        ec2 = boto3.client("ec2", aws_access_key_id=access_key_id,
                           aws_secret_access_key=secret_access_key, region_name=region)
        rds = boto3.client("rds", aws_access_key_id=access_key_id,
                           aws_secret_access_key=secret_access_key, region_name=region)
        cw  = boto3.client("cloudwatch", aws_access_key_id=access_key_id,
                           aws_secret_access_key=secret_access_key, region_name=region)
        results.extend(_rightsize_ec2(ec2, cw, region))
        results.extend(_rightsize_rds(rds, cw, region))

    results.sort(key=lambda r: r.estimated_savings_usd, reverse=True)
    return results


def _rightsize_ec2(ec2, cw, region: str) -> list[RightsizingRecommendation]:
    now   = datetime.now(timezone.utc)
    start = now - timedelta(days=_WINDOW_DAYS)
    result = []

    try:
        pager = ec2.get_paginator("describe_instances")
        for page in pager.paginate(
            Filters=[{"Name": "instance-state-name", "Values": ["running"]}]
        ):
            for res in page["Reservations"]:
                for inst in res["Instances"]:
                    itype  = inst.get("InstanceType", "")
                    family, _, size = itype.partition(".")
                    if family not in _EC2_SIZES:
                        continue
                    sizes = _EC2_SIZES[family]
                    if size not in sizes:
                        continue
                    idx = sizes.index(size)
                    if idx == 0:
                        continue  # already smallest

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
                    except (BotoCoreError, ClientError):
                        continue

                    if avg_cpu >= _CPU_MED_CONF:
                        continue

                    # Try memory (requires CloudWatch agent)
                    avg_mem: float | None = None
                    try:
                        mem_pts = cw.get_metric_statistics(
                            Namespace="CWAgent", MetricName="mem_used_percent",
                            Dimensions=dims, StartTime=start, EndTime=now,
                            Period=3600, Statistics=["Average"],
                        )["Datapoints"]
                        if mem_pts:
                            avg_mem = sum(d["Average"] for d in mem_pts) / len(mem_pts)
                    except (BotoCoreError, ClientError):
                        pass

                    step       = 2 if avg_cpu < _CPU_HIGH_CONF else 1
                    new_idx    = max(0, idx - step)
                    new_size   = sizes[new_idx]
                    new_type   = f"{family}.{new_size}"
                    confidence = "high" if avg_cpu < _CPU_HIGH_CONF else "medium"

                    current_hr = _EC2_PRICES.get(itype)
                    new_hr     = _EC2_PRICES.get(new_type)
                    if current_hr is None or new_hr is None:
                        continue

                    current_mo = round(current_hr * _HOURS_PER_MONTH, 2)
                    new_mo     = round(new_hr * _HOURS_PER_MONTH, 2)
                    savings    = round(current_mo - new_mo, 2)
                    if savings <= 0:
                        continue

                    mem_note = f", memory {avg_mem:.0f}%" if avg_mem is not None else ""
                    result.append(RightsizingRecommendation(
                        resource_id=iid,
                        resource_type="ec2",
                        name=_tag(inst, "Name") or iid,
                        region=region,
                        current_type=itype,
                        recommended_type=new_type,
                        current_monthly_cost_usd=current_mo,
                        estimated_monthly_cost_usd=new_mo,
                        estimated_savings_usd=savings,
                        avg_cpu_pct=round(avg_cpu, 1),
                        avg_memory_pct=round(avg_mem, 1) if avg_mem is not None else None,
                        confidence=confidence,
                        reason=(
                            f"Underutilized over {_WINDOW_DAYS} days: "
                            f"avg CPU {avg_cpu:.1f}%{mem_note}"
                        ),
                    ))
    except (BotoCoreError, ClientError) as exc:
        logger.warning("[rightsizing:aws:%s] EC2 describe: %s", region, exc)
    return result


def _rightsize_rds(rds, cw, region: str) -> list[RightsizingRecommendation]:
    now   = datetime.now(timezone.utc)
    start = now - timedelta(days=_WINDOW_DAYS)
    result = []

    try:
        pager = rds.get_paginator("describe_db_instances")
        for page in pager.paginate():
            for db in page["DBInstances"]:
                if db.get("DBInstanceStatus") != "available":
                    continue
                db_class = db.get("DBInstanceClass", "")
                db_id    = db.get("DBInstanceIdentifier", "")

                # "db.m5.large" → family="db.m5", size="large"
                parts = db_class.rsplit(".", 1)
                if len(parts) != 2:
                    continue
                family, size = parts[0], parts[1]
                if family not in _RDS_SIZES:
                    continue
                sizes = _RDS_SIZES[family]
                if size not in sizes:
                    continue
                idx = sizes.index(size)
                if idx == 0:
                    continue

                dims = [{"Name": "DBInstanceIdentifier", "Value": db_id}]
                try:
                    cpu_pts = cw.get_metric_statistics(
                        Namespace="AWS/RDS", MetricName="CPUUtilization",
                        Dimensions=dims, StartTime=start, EndTime=now,
                        Period=3600, Statistics=["Average"],
                    )["Datapoints"]
                    if not cpu_pts:
                        continue
                    avg_cpu = sum(d["Average"] for d in cpu_pts) / len(cpu_pts)
                except (BotoCoreError, ClientError):
                    continue

                if avg_cpu >= _CPU_MED_CONF:
                    continue

                avg_mem: float | None = None
                total_ram = _RDS_RAM_GB.get(db_class)
                if total_ram:
                    try:
                        mem_pts = cw.get_metric_statistics(
                            Namespace="AWS/RDS", MetricName="FreeableMemory",
                            Dimensions=dims, StartTime=start, EndTime=now,
                            Period=3600, Statistics=["Average"],
                        )["Datapoints"]
                        if mem_pts:
                            avg_free_gb = (sum(d["Average"] for d in mem_pts) / len(mem_pts)) / 1e9
                            avg_mem = round((1 - avg_free_gb / total_ram) * 100, 1)
                    except (BotoCoreError, ClientError):
                        pass

                # IOPS and connection depth (OptScale-style)
                p99_iops: float | None    = None
                p99_conns: float | None   = None
                try:
                    iops_r = cw.get_metric_statistics(
                        Namespace="AWS/RDS", MetricName="ReadIOPS",
                        Dimensions=dims, StartTime=start, EndTime=now,
                        Period=3600, Statistics=["p99"],
                        ExtendedStatistics=["p99"],
                    )["Datapoints"]
                    iops_w = cw.get_metric_statistics(
                        Namespace="AWS/RDS", MetricName="WriteIOPS",
                        Dimensions=dims, StartTime=start, EndTime=now,
                        Period=3600, Statistics=["p99"],
                        ExtendedStatistics=["p99"],
                    )["Datapoints"]
                    if iops_r and iops_w:
                        p99_r = max(d.get("ExtendedStatistics", {}).get("p99", 0) for d in iops_r)
                        p99_w = max(d.get("ExtendedStatistics", {}).get("p99", 0) for d in iops_w)
                        p99_iops = round(p99_r + p99_w, 0)
                except (BotoCoreError, ClientError):
                    pass
                try:
                    conn_pts = cw.get_metric_statistics(
                        Namespace="AWS/RDS", MetricName="DatabaseConnections",
                        Dimensions=dims, StartTime=start, EndTime=now,
                        Period=3600, Statistics=["Maximum"],
                    )["Datapoints"]
                    if conn_pts:
                        p99_conns = round(max(d["Maximum"] for d in conn_pts), 0)
                except (BotoCoreError, ClientError):
                    pass

                step       = 2 if avg_cpu < _CPU_HIGH_CONF else 1
                new_idx    = max(0, idx - step)
                new_size   = sizes[new_idx]
                new_class  = f"{family}.{new_size}"
                confidence = "high" if avg_cpu < _CPU_HIGH_CONF else "medium"

                current_hr = _RDS_PRICES.get(db_class)
                new_hr     = _RDS_PRICES.get(new_class)
                if current_hr is None or new_hr is None:
                    continue

                current_mo = round(current_hr * _HOURS_PER_MONTH, 2)
                new_mo     = round(new_hr * _HOURS_PER_MONTH, 2)
                savings    = round(current_mo - new_mo, 2)
                if savings <= 0:
                    continue

                engine   = db.get("Engine", "")
                mem_note  = f", memory {avg_mem:.0f}%" if avg_mem is not None else ""
                iops_note = f", p99 IOPS {p99_iops:.0f}" if p99_iops is not None else ""
                conn_note = f", max conns {p99_conns:.0f}" if p99_conns is not None else ""
                details   = {"avg_cpu_pct": round(avg_cpu, 1)}
                if p99_iops  is not None: details["p99_iops"]        = p99_iops
                if p99_conns is not None: details["max_connections"]  = p99_conns
                if avg_mem   is not None: details["avg_memory_pct"]  = avg_mem

                result.append(RightsizingRecommendation(
                    resource_id=db_id,
                    resource_type="rds",
                    name=db_id,
                    region=region,
                    current_type=db_class,
                    recommended_type=new_class,
                    current_monthly_cost_usd=current_mo,
                    estimated_monthly_cost_usd=new_mo,
                    estimated_savings_usd=savings,
                    avg_cpu_pct=round(avg_cpu, 1),
                    avg_memory_pct=avg_mem,
                    confidence=confidence,
                    reason=(
                        f"RDS ({engine}) underutilized over {_WINDOW_DAYS} days: "
                        f"avg CPU {avg_cpu:.1f}%{mem_note}{iops_note}{conn_note}"
                    ),
                ))
    except (BotoCoreError, ClientError) as exc:
        logger.warning("[rightsizing:aws:%s] RDS: %s", region, exc)
    return result


def _get_regions(access_key_id: str, secret_access_key: str) -> list[str]:
    try:
        ec2 = boto3.client("ec2", aws_access_key_id=access_key_id,
                           aws_secret_access_key=secret_access_key, region_name="us-east-1")
        return [r["RegionName"] for r in ec2.describe_regions()["Regions"]]
    except Exception:
        return ["us-east-1", "eu-west-1", "ap-southeast-1"]


def _tag(resource: dict, key: str) -> str:
    return next((t["Value"] for t in resource.get("Tags", []) if t["Key"] == key), "")
