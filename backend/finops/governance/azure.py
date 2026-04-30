from __future__ import annotations

import logging

import requests
from azure.identity import ClientSecretCredential

from backend.shared.schemas.finops import GovernanceFinding

logger = logging.getLogger(__name__)

_OPEN_PREFIXES   = {"*", "Internet", "0.0.0.0/0", "Any"}
_DANGEROUS_PORTS = {"22", "3389", "*"}


def scan_azure(
    client_id: str,
    client_secret: str,
    tenant_id: str,
    subscription_id: str,
) -> list[GovernanceFinding]:
    credential = ClientSecretCredential(tenant_id, client_id, client_secret)
    token      = credential.get_token("https://management.azure.com/.default").token
    headers    = {"Authorization": f"Bearer {token}"}
    base       = f"https://management.azure.com/subscriptions/{subscription_id}"

    findings: list[GovernanceFinding] = []
    findings.extend(_check_nsgs(headers, base))
    return findings


def _check_nsgs(headers: dict, base: str) -> list[GovernanceFinding]:
    findings: list[GovernanceFinding] = []
    try:
        url = f"{base}/providers/Microsoft.Network/networkSecurityGroups?api-version=2023-05-01"
        r   = requests.get(url, headers=headers, timeout=30)
        r.raise_for_status()
        for nsg in r.json().get("value", []):
            nsg_name = nsg.get("name", "unknown")
            location = nsg.get("location", "unknown")
            for rule in nsg.get("properties", {}).get("securityRules", []):
                props    = rule.get("properties", {})
                if props.get("access") != "Allow" or props.get("direction") != "Inbound":
                    continue
                src = props.get("sourceAddressPrefix", "")
                if src not in _OPEN_PREFIXES:
                    continue
                dest_port = props.get("destinationPortRange", "")
                if dest_port not in _DANGEROUS_PORTS:
                    continue
                label = "SSH" if dest_port == "22" else ("RDP" if dest_port == "3389" else "all ports")
                findings.append(GovernanceFinding(
                    finding_type="insecure_nsg",
                    severity="high",
                    resource_id=nsg["id"],
                    resource_type="network_security_group",
                    resource_name=nsg_name,
                    region=location,
                    description=f"NSG '{nsg_name}' allows {label} inbound from any source ({src})",
                    recommendation="Restrict NSG inbound rules to specific IP ranges",
                    details={"rule_name": rule.get("name"), "priority": props.get("priority")},
                ))
    except Exception as exc:
        logger.warning("[governance:azure] NSG: %s", exc)
    return findings
