from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import requests
from azure.identity import ClientSecretCredential

from backend.shared.schemas.finops import GovernanceFinding

logger = logging.getLogger(__name__)

_OPEN_PREFIXES   = {"*", "Internet", "0.0.0.0/0", "Any"}
_DANGEROUS_PORTS = {"22", "3389", "*"}
_SP_INACTIVE_DAYS = 90   # flag service principals unused for this long

# Microsoft first-party tenant IDs — service principals owned by these are
# Microsoft-managed infrastructure and should never be flagged.
_MICROSOFT_TENANT_IDS = {
    "f8cdef31-a31e-4b4a-93e4-5f571e91255a",  # Microsoft Services
    "72f988bf-86f1-41af-91ab-2d7cd011db47",  # Microsoft Corp
    "47df5bb7-e6bc-4766-05e6-aef9187f6d26",  # Microsoft (alt)
    "33e01921-4d64-4f8c-a055-5bdaffd5e33d",  # Microsoft Azure
}


def scan_azure(
    client_id: str,
    client_secret: str,
    tenant_id: str,
    subscription_id: str,
) -> list[GovernanceFinding]:
    credential  = ClientSecretCredential(tenant_id, client_id, client_secret)
    mgmt_token  = credential.get_token("https://management.azure.com/.default").token
    mgmt_hdrs   = {"Authorization": f"Bearer {mgmt_token}"}
    base        = f"https://management.azure.com/subscriptions/{subscription_id}"

    findings: list[GovernanceFinding] = []
    findings.extend(_check_nsgs(mgmt_hdrs, base))
    findings.extend(_check_public_storage(mgmt_hdrs, base))

    # Graph API requires a separate token
    try:
        graph_token = credential.get_token("https://graph.microsoft.com/.default").token
        graph_hdrs  = {"Authorization": f"Bearer {graph_token}"}
        findings.extend(_check_inactive_service_principals(graph_hdrs, tenant_id))
    except Exception as exc:
        logger.warning("[governance:azure] Graph token: %s", exc)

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


def _check_public_storage(headers: dict, base: str) -> list[GovernanceFinding]:
    findings: list[GovernanceFinding] = []
    try:
        url = f"{base}/providers/Microsoft.Storage/storageAccounts?api-version=2023-01-01"
        r   = requests.get(url, headers=headers, timeout=30)
        r.raise_for_status()
        for acct in r.json().get("value", []):
            name     = acct.get("name", "unknown")
            location = acct.get("location", "unknown")
            props    = acct.get("properties", {})
            # allowBlobPublicAccess: true (or missing) means containers can be set public
            public_access = props.get("allowBlobPublicAccess", True)
            if public_access is True or public_access is None:
                findings.append(GovernanceFinding(
                    finding_type="public_storage",
                    severity="medium",
                    resource_id=acct["id"],
                    resource_type="storage_account",
                    resource_name=name,
                    region=location,
                    description=(
                        f"Storage account '{name}' has blob public access enabled — "
                        "individual containers can be made publicly readable"
                    ),
                    recommendation="Set allowBlobPublicAccess=false unless public read is intentional",
                    details={"allow_blob_public_access": public_access},
                ))
    except Exception as exc:
        logger.warning("[governance:azure] storage public access: %s", exc)
    return findings


def _check_inactive_service_principals(graph_headers: dict, tenant_id: str) -> list[GovernanceFinding]:
    findings: list[GovernanceFinding] = []
    cutoff = (datetime.now(timezone.utc) - timedelta(days=_SP_INACTIVE_DAYS)).isoformat()
    try:
        url = (
            "https://graph.microsoft.com/v1.0/servicePrincipals"
            "?$select=id,displayName,appId,appOwnerOrganizationId,createdDateTime,signInActivity,accountEnabled"
            "&$top=100"
        )
        while url:
            r = requests.get(url, headers=graph_headers, timeout=30)
            r.raise_for_status()
            data = r.json()
            for sp in data.get("value", []):
                # Skip Microsoft first-party service principals — they are
                # managed by Microsoft and will never have user sign-in activity.
                owner_tenant = sp.get("appOwnerOrganizationId") or ""
                if owner_tenant.lower() in _MICROSOFT_TENANT_IDS:
                    continue

                if not sp.get("accountEnabled", True):
                    continue   # already disabled by an admin — not a concern

                display   = sp.get("displayName", "unknown")
                sp_id     = sp.get("id", "unknown")
                app_id    = sp.get("appId")
                activity  = sp.get("signInActivity") or {}
                last_sign = activity.get("lastSignInDateTime")

                if last_sign is None:
                    findings.append(GovernanceFinding(
                        finding_type="inactive_service_principal",
                        severity="medium",
                        resource_id=sp_id,
                        resource_type="service_principal",
                        resource_name=display,
                        region="global",
                        description=f"Service principal '{display}' has never signed in",
                        recommendation="Disable or delete unused service principals to reduce attack surface",
                        details={"app_id": app_id, "owner_tenant": owner_tenant},
                    ))
                elif last_sign < cutoff:
                    findings.append(GovernanceFinding(
                        finding_type="inactive_service_principal",
                        severity="medium",
                        resource_id=sp_id,
                        resource_type="service_principal",
                        resource_name=display,
                        region="global",
                        description=(
                            f"Service principal '{display}' has not signed in for "
                            f">{_SP_INACTIVE_DAYS} days (last: {last_sign[:10]})"
                        ),
                        recommendation="Disable or delete inactive service principals",
                        details={"app_id": app_id, "last_sign_in": last_sign},
                    ))

            url = data.get("@odata.nextLink")
    except Exception as exc:
        logger.warning("[governance:azure] service principals: %s", exc)
    return findings
