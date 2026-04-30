"""
Thin credential validators for AWS, Azure, and GCP.
Each makes the minimal read-only API call that proves credentials are valid
and returns the canonical account identifier.
"""
from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger(__name__)


class CredentialValidationError(Exception):
    pass


def validate_aws(access_key_id: str, secret_access_key: str) -> dict[str, Any]:
    """
    Calls STS GetCallerIdentity — the canonical proof-of-identity call for AWS.
    Requires no IAM permissions beyond valid credentials.
    Returns {"account_id": "123456789012", "user_arn": "arn:aws:iam::..."}
    """
    try:
        import boto3
        from botocore.exceptions import ClientError, NoCredentialsError
    except ImportError:
        raise CredentialValidationError("boto3 is not installed; run: pip install boto3")

    try:
        sts = boto3.client(
            "sts",
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
        )
        identity = sts.get_caller_identity()
        return {
            "account_id": identity["Account"],
            "user_arn": identity.get("Arn", ""),
        }
    except (ClientError, NoCredentialsError) as exc:
        raise CredentialValidationError(f"AWS validation failed: {exc}") from exc


def validate_azure(
    client_id: str,
    client_secret: str,
    tenant_id: str,
    subscription_id: str,
) -> dict[str, Any]:
    """
    Fetches subscription details using the service principal.
    Proves the SP exists and has at least Reader on the subscription.
    Returns {"account_id": subscription_id, "display_name": "..."}
    """
    try:
        from azure.identity import ClientSecretCredential
        from azure.mgmt.subscription import SubscriptionClient
        from azure.core.exceptions import ClientAuthenticationError, HttpResponseError
    except ImportError:
        raise CredentialValidationError(
            "azure-identity or azure-mgmt-subscription is not installed"
        )

    try:
        credential = ClientSecretCredential(
            tenant_id=tenant_id,
            client_id=client_id,
            client_secret=client_secret,
        )
        client = SubscriptionClient(credential)
        sub = client.subscriptions.get(subscription_id)
        return {
            "account_id": subscription_id,
            "display_name": sub.display_name or "",
        }
    except (ClientAuthenticationError, HttpResponseError) as exc:
        raise CredentialValidationError(f"Azure validation failed: {exc}") from exc


def validate_kubernetes(creds: dict) -> dict[str, Any]:
    """
    Connect to the cluster and call /version to prove the credentials work.
    Returns {"account_id": server_url_or_cluster_name, "server_version": "v1.28.5"}
    """
    try:
        from backend.finops.ingestion.kubernetes import _build_kube_client
        from kubernetes.client import VersionApi
    except ImportError:
        raise CredentialValidationError(
            "kubernetes package not installed — run: pip install kubernetes"
        )
    try:
        api_client = _build_kube_client(creds)
        version_info = VersionApi(api_client).get_code()
        server_version = f"v{version_info.major}.{version_info.minor}"
        # Derive a stable account_id from the cluster name or api_server
        account_id = (
            creds.get("cluster_name")
            or creds.get("api_server", "").replace("https://", "").split(":")[0]
            or "k8s-cluster"
        )
        return {"account_id": account_id, "server_version": server_version}
    except Exception as exc:
        raise CredentialValidationError(f"Kubernetes validation failed: {exc}") from exc


def validate_gcp(service_account_json: str, project_id: str) -> dict[str, Any]:
    """
    Calls Cloud Resource Manager to get project metadata.
    Proves the service account key is valid and has at least Viewer on the project.
    Returns {"account_id": project_id, "project_name": "..."}
    """
    try:
        from google.oauth2 import service_account
        from googleapiclient.discovery import build
    except ImportError:
        raise CredentialValidationError(
            "google-auth or google-api-python-client is not installed"
        )

    try:
        key_data = json.loads(service_account_json)
        creds = service_account.Credentials.from_service_account_info(
            key_data,
            scopes=["https://www.googleapis.com/auth/cloud-platform.read-only"],
        )
        rm = build("cloudresourcemanager", "v1", credentials=creds, cache_discovery=False)
        project = rm.projects().get(projectId=project_id).execute()
        return {
            "account_id": project_id,
            "project_name": project.get("name", ""),
        }
    except Exception as exc:
        raise CredentialValidationError(f"GCP validation failed: {exc}") from exc
