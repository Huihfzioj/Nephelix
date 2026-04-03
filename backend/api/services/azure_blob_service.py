"""Azure Blob Storage service for policy file management."""

import logging
import io
from typing import Optional
from azure.storage.blob import BlobServiceClient, BlobSasPermissions, generate_blob_sas
from datetime import datetime, timedelta
from backend.shared.config import settings

logger = logging.getLogger(__name__)

CONTAINER_NAME = "policies"


class AzureBlobService:
    """Service for managing policy files in Azure Blob Storage."""

    def __init__(self):
        """Initialize Azure Blob Storage client."""
        if not settings.AZURE_STORAGE_CONNECTION_STRING:
            logger.warning(
                "[Azure] AZURE_STORAGE_CONNECTION_STRING not configured; "
                "blob operations will fail"
            )
            self.client = None
        else:
            self.client = BlobServiceClient.from_connection_string(
                settings.AZURE_STORAGE_CONNECTION_STRING
            )
            self._ensure_container()

    def _ensure_container(self):
        """Ensure the policies container exists."""
        if not self.client:
            return
        try:
            container_client = self.client.get_container_client(CONTAINER_NAME)
            container_client.get_container_properties()
            logger.info(f"[Azure] Container '{CONTAINER_NAME}' ready")
        except Exception as e:
            logger.info(
                f"[Azure] Container '{CONTAINER_NAME}' doesn't exist, creating..."
            )
            try:
                self.client.create_container(name=CONTAINER_NAME)
                logger.info(f"[Azure] Container '{CONTAINER_NAME}' created")
            except Exception as create_error:
                logger.error(
                    f"[Azure] Failed to create container: {create_error}"
                )

    def upload_policy(self, policy_id: str, org_id: str, provider: str, rego_code: str) -> str:
        """
        Upload a Rego policy file to Azure Blob Storage.
        
        Args:
            policy_id: Unique policy identifier
            org_id: Organization ID
            provider: Cloud provider (aws, azure, gcp)
            rego_code: Rego policy code content
            
        Returns:
            Blob path in format: policies/{org_id}/{provider}/{policy_id}.rego
        """
        if not self.client:
            raise RuntimeError(
                "Azure Blob Storage not configured. "
                "Set AZURE_STORAGE_CONNECTION_STRING in .env"
            )

        blob_path = f"policies/{org_id}/{provider}/{policy_id}.rego"
        
        try:
            blob_client = self.client.get_blob_client(
                container=CONTAINER_NAME,
                blob=blob_path
            )
            blob_client.upload_blob(rego_code, overwrite=True)
            logger.info(f"[Azure] Policy uploaded: {blob_path}")
            return blob_path
        except Exception as e:
            logger.error(f"[Azure] Failed to upload policy: {e}")
            raise

    def download_policy(self, blob_path: str) -> str:
        """
        Download a Rego policy file from Azure Blob Storage.
        
        Args:
            blob_path: Path to blob (e.g., "policies/{org_id}/{provider}/{policy_id}.rego")
            
        Returns:
            Rego policy code as string
        """
        if not self.client:
            raise RuntimeError("Azure Blob Storage not configured")

        try:
            blob_client = self.client.get_blob_client(
                container=CONTAINER_NAME,
                blob=blob_path
            )
            download_stream = blob_client.download_blob()
            return download_stream.readall().decode("utf-8")
        except Exception as e:
            logger.error(f"[Azure] Failed to download policy {blob_path}: {e}")
            raise

    def delete_policy(self, blob_path: str):
        """
        Delete a Rego policy file from Azure Blob Storage.
        
        Args:
            blob_path: Path to blob
        """
        if not self.client:
            raise RuntimeError("Azure Blob Storage not configured")

        try:
            blob_client = self.client.get_blob_client(
                container=CONTAINER_NAME,
                blob=blob_path
            )
            blob_client.delete_blob()
            logger.info(f"[Azure] Policy deleted: {blob_path}")
        except Exception as e:
            logger.error(f"[Azure] Failed to delete policy {blob_path}: {e}")
            raise

    def get_download_url(self, blob_path: str, expiry_hours: int = 24) -> str:
        """
        Generate a temporary download URL for a policy file.
        
        Args:
            blob_path: Path to blob
            expiry_hours: URL validity in hours
            
        Returns:
            Temporary SAS URL for downloading the blob
        """
        if not self.client:
            raise RuntimeError("Azure Blob Storage not configured")

        try:
            account_name = self.client.account_name
            account_key = self.client.credential.account_key if hasattr(self.client.credential, 'account_key') else None
            
            if not account_key:
                # Fallback: return blob URL without SAS
                blob_client = self.client.get_blob_client(
                    container=CONTAINER_NAME,
                    blob=blob_path
                )
                return blob_client.url
            
            # Generate SAS URL
            sas_token = generate_blob_sas(
                account_name=account_name,
                container_name=CONTAINER_NAME,
                blob_name=blob_path,
                account_key=account_key,
                permission=BlobSasPermissions(read=True),
                expiry=datetime.utcnow() + timedelta(hours=expiry_hours),
            )
            
            return f"https://{account_name}.blob.core.windows.net/{CONTAINER_NAME}/{blob_path}?{sas_token}"
        except Exception as e:
            logger.warning(f"[Azure] Failed to generate SAS URL: {e}. Returning blob URL.")
            blob_client = self.client.get_blob_client(
                container=CONTAINER_NAME,
                blob=blob_path
            )
            return blob_client.url


# Global service instance
blob_service = AzureBlobService()
