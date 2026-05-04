from __future__ import annotations

import json
import logging

from google.oauth2 import service_account
from googleapiclient import discovery

from backend.shared.schemas.finops import GovernanceFinding

logger = logging.getLogger(__name__)

_OPEN_RANGES    = {"0.0.0.0/0", "::/0"}
_RISKY_PORTS    = {"22", "3389"}


_OVERPERMISSIVE_ROLES = {"roles/editor", "roles/owner"}
_PUBLIC_MEMBERS       = {"allUsers", "allAuthenticatedUsers"}


def scan_gcp(service_account_json: str, project_id: str) -> list[GovernanceFinding]:
    findings: list[GovernanceFinding] = []
    findings.extend(_check_firewall_rules(service_account_json, project_id))
    findings.extend(_check_public_gcs_buckets(service_account_json, project_id))
    findings.extend(_check_overpermissive_iam(service_account_json, project_id))
    return findings


def _check_firewall_rules(service_account_json: str, project_id: str) -> list[GovernanceFinding]:
    findings: list[GovernanceFinding] = []
    try:
        creds   = service_account.Credentials.from_service_account_info(
            json.loads(service_account_json),
            scopes=["https://www.googleapis.com/auth/cloud-platform"],
        )
        compute = discovery.build("compute", "v1", credentials=creds, cache_discovery=False)
        result  = compute.firewalls().list(project=project_id).execute()

        for fw in result.get("items", []):
            if fw.get("direction", "INGRESS") != "INGRESS":
                continue
            source_ranges = set(fw.get("sourceRanges", []))
            if not source_ranges & _OPEN_RANGES:
                continue

            network = fw.get("network", "").split("/")[-1]
            for allow in fw.get("allowed", []):
                protocol = allow.get("IPProtocol", "")
                ports    = allow.get("ports", [])

                if protocol == "all" or not ports:
                    findings.append(GovernanceFinding(
                        finding_type="insecure_firewall",
                        severity="high",
                        resource_id=fw["selfLink"],
                        resource_type="firewall_rule",
                        resource_name=fw["name"],
                        region="global",
                        description=(
                            f"Firewall rule '{fw['name']}' allows all {protocol} traffic from 0.0.0.0/0"
                        ),
                        recommendation="Restrict firewall rules to specific source IPs and ports",
                        details={"network": network},
                    ))
                else:
                    for port in ports:
                        if str(port) in _RISKY_PORTS:
                            label = "SSH" if str(port) == "22" else "RDP"
                            findings.append(GovernanceFinding(
                                finding_type="insecure_firewall",
                                severity="high",
                                resource_id=fw["selfLink"],
                                resource_type="firewall_rule",
                                resource_name=fw["name"],
                                region="global",
                                description=(
                                    f"Firewall rule '{fw['name']}' allows {label} from 0.0.0.0/0"
                                ),
                                recommendation="Restrict firewall rules to specific source IP ranges",
                                details={"network": network},
                            ))
                            break
    except Exception as exc:
        logger.warning("[governance:gcp] firewall: %s", exc)
    return findings


def _check_public_gcs_buckets(service_account_json: str, project_id: str) -> list[GovernanceFinding]:
    findings: list[GovernanceFinding] = []
    try:
        creds   = service_account.Credentials.from_service_account_info(
            json.loads(service_account_json),
            scopes=["https://www.googleapis.com/auth/cloud-platform"],
        )
        storage = discovery.build("storage", "v1", credentials=creds, cache_discovery=False)
        buckets = storage.buckets().list(project=project_id).execute()

        for bucket in buckets.get("items", []):
            bname = bucket["name"]
            try:
                policy = storage.buckets().getIamPolicy(bucket=bname).execute()
                for binding in policy.get("bindings", []):
                    members = set(binding.get("members", []))
                    if members & _PUBLIC_MEMBERS:
                        role    = binding.get("role", "unknown")
                        pub_mem = list(members & _PUBLIC_MEMBERS)[0]
                        findings.append(GovernanceFinding(
                            finding_type="public_gcs_bucket",
                            severity="high",
                            resource_id=f"//storage.googleapis.com/{bname}",
                            resource_type="gcs_bucket",
                            resource_name=bname,
                            region=bucket.get("location", "global").lower(),
                            description=(
                                f"GCS bucket '{bname}' grants '{role}' to '{pub_mem}' — publicly accessible"
                            ),
                            recommendation="Remove allUsers/allAuthenticatedUsers from bucket IAM unless intentional",
                            details={"role": role, "public_member": pub_mem},
                        ))
                        break
            except Exception:
                pass
    except Exception as exc:
        logger.warning("[governance:gcp] GCS public buckets: %s", exc)
    return findings


def _check_overpermissive_iam(service_account_json: str, project_id: str) -> list[GovernanceFinding]:
    findings: list[GovernanceFinding] = []
    try:
        creds = service_account.Credentials.from_service_account_info(
            json.loads(service_account_json),
            scopes=["https://www.googleapis.com/auth/cloud-platform"],
        )
        crm    = discovery.build("cloudresourcemanager", "v1", credentials=creds, cache_discovery=False)
        policy = crm.projects().getIamPolicy(resource=project_id, body={}).execute()

        for binding in policy.get("bindings", []):
            role = binding.get("role", "")
            if role not in _OVERPERMISSIVE_ROLES:
                continue
            for member in binding.get("members", []):
                if member.startswith("serviceAccount:") or member.startswith("user:"):
                    findings.append(GovernanceFinding(
                        finding_type="overpermissive_iam",
                        severity="high" if role == "roles/owner" else "medium",
                        resource_id=f"//cloudresourcemanager.googleapis.com/projects/{project_id}",
                        resource_type="iam_binding",
                        resource_name=f"{project_id}/{role}",
                        region="global",
                        description=(
                            f"'{member}' has '{role}' on project '{project_id}' — overpermissive"
                        ),
                        recommendation=(
                            f"Replace '{role}' with a more specific predefined role following least-privilege"
                        ),
                        details={"role": role, "member": member},
                    ))
    except Exception as exc:
        logger.warning("[governance:gcp] overpermissive IAM: %s", exc)
    return findings
