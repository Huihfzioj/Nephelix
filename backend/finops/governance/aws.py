from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from backend.shared.schemas.finops import GovernanceFinding

logger = logging.getLogger(__name__)

_INACTIVE_DAYS  = 90
_RISKY_PORTS    = {22, 3389}


def scan_aws(access_key_id: str, secret_access_key: str) -> list[GovernanceFinding]:
    findings: list[GovernanceFinding] = []
    findings.extend(_check_insecure_sgs(access_key_id, secret_access_key))
    findings.extend(_check_inactive_iam(access_key_id, secret_access_key))
    return findings


def _regions(access_key_id: str, secret_access_key: str) -> list[str]:
    try:
        ec2 = boto3.client("ec2", aws_access_key_id=access_key_id,
                           aws_secret_access_key=secret_access_key, region_name="us-east-1")
        return [r["RegionName"] for r in ec2.describe_regions()["Regions"]]
    except Exception:
        return ["us-east-1", "eu-west-1", "ap-southeast-1"]


def _check_insecure_sgs(access_key_id: str, secret_access_key: str) -> list[GovernanceFinding]:
    findings: list[GovernanceFinding] = []
    for region in _regions(access_key_id, secret_access_key):
        try:
            ec2   = boto3.client("ec2", aws_access_key_id=access_key_id,
                                 aws_secret_access_key=secret_access_key, region_name=region)
            pager = ec2.get_paginator("describe_security_groups")
            for page in pager.paginate():
                for sg in page["SecurityGroups"]:
                    issues = _sg_issues(sg)
                    for desc in issues:
                        findings.append(GovernanceFinding(
                            finding_type="insecure_sg",
                            severity="high",
                            resource_id=sg["GroupId"],
                            resource_type="security_group",
                            resource_name=sg.get("GroupName", sg["GroupId"]),
                            region=region,
                            description=desc,
                            recommendation="Restrict ingress to specific CIDRs instead of 0.0.0.0/0",
                            details={"vpc_id": sg.get("VpcId", "")},
                        ))
        except (BotoCoreError, ClientError) as exc:
            logger.debug("[governance:aws] SG %s: %s", region, exc)
    return findings


def _sg_issues(sg: dict) -> list[str]:
    issues: list[str] = []
    name = sg.get("GroupName", sg["GroupId"])
    for rule in sg.get("IpPermissions", []):
        proto     = rule.get("IpProtocol", "")
        from_port = rule.get("FromPort", -1)
        for r in rule.get("IpRanges", []) + rule.get("Ipv6Ranges", []):
            cidr = r.get("CidrIp") or r.get("CidrIpv6", "")
            if cidr not in ("0.0.0.0/0", "::/0"):
                continue
            if proto == "-1":
                issues.append(f"{name}: all traffic allowed from {cidr}")
            elif from_port in _RISKY_PORTS:
                label = "SSH" if from_port == 22 else "RDP"
                issues.append(f"{name}: {label} (:{from_port}) open from {cidr}")
            if len(issues) >= 3:
                return issues
    return issues


def _check_inactive_iam(access_key_id: str, secret_access_key: str) -> list[GovernanceFinding]:
    findings: list[GovernanceFinding] = []
    cutoff = datetime.now(timezone.utc) - timedelta(days=_INACTIVE_DAYS)
    try:
        iam   = boto3.client("iam", aws_access_key_id=access_key_id,
                             aws_secret_access_key=secret_access_key)
        pager = iam.get_paginator("list_users")
        for page in pager.paginate():
            for user in page["Users"]:
                uname = user["UserName"]
                try:
                    iam.get_login_profile(UserName=uname)
                except ClientError as e:
                    if e.response["Error"]["Code"] == "NoSuchEntity":
                        continue
                    raise

                last = user.get("PasswordLastUsed")
                if last is None:
                    desc = f"IAM user {uname} has console access but has never logged in"
                    sev  = "medium"
                elif last < cutoff:
                    days = (datetime.now(timezone.utc) - last).days
                    desc = f"IAM user {uname} last logged in {days} days ago"
                    sev  = "high" if days > 180 else "medium"
                else:
                    continue

                findings.append(GovernanceFinding(
                    finding_type="inactive_iam",
                    severity=sev,
                    resource_id=user["UserId"],
                    resource_type="iam_user",
                    resource_name=uname,
                    region="global",
                    description=desc,
                    recommendation=f"Disable or delete IAM user {uname} if no longer needed",
                    details={"arn": user["Arn"]},
                ))
    except (BotoCoreError, ClientError) as exc:
        logger.warning("[governance:aws] IAM: %s", exc)
    return findings
