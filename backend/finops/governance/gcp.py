from __future__ import annotations

import json
import logging

from google.oauth2 import service_account
from googleapiclient import discovery

from backend.shared.schemas.finops import GovernanceFinding

logger = logging.getLogger(__name__)

_OPEN_RANGES    = {"0.0.0.0/0", "::/0"}
_RISKY_PORTS    = {"22", "3389"}


def scan_gcp(service_account_json: str, project_id: str) -> list[GovernanceFinding]:
    findings: list[GovernanceFinding] = []
    findings.extend(_check_firewall_rules(service_account_json, project_id))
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
