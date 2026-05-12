import logging
import re
from typing import Optional
import uuid
 
from azure.core.exceptions import ResourceNotFoundError
from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient
from azure.mgmt.keyvault import KeyVaultManagementClient
from azure.mgmt.keyvault.models import (
    Sku, SkuName, VaultCreateOrUpdateParameters, VaultProperties,
)
from azure.mgmt.authorization import AuthorizationManagementClient
from azure.mgmt.authorization.models import RoleAssignmentCreateParameters
 
logger = logging.getLogger(__name__)
 
# Azure built-in role definition IDs (these are stable across all tenants)
KEY_VAULT_SECRETS_OFFICER_ROLE = "b86a8fe4-44ce-4948-aee5-eccb2c155cd7"
KEY_VAULT_SECRETS_USER_ROLE    = "4633458b-17de-408a-b874-0445c86b69e6"
 
# Credential type labels stored as secret tags — never in the secret name
CREDENTIAL_TYPES = {
    "github_token",
    "azure_service_principal",
    "aws_access_key",
    "gcp_service_account",
    "docker_registry",
    "ssh_private_key",
    "generic",
}
 
 
def _sanitize_vault_name(raw: str) -> str:
    """
    Key Vault names: 3-24 chars, alphanumeric + hyphens, start/end with alphanumeric.
    We derive them from org/user IDs deterministically.
    """
    cleaned = re.sub(r"[^a-zA-Z0-9-]", "", raw)
    return cleaned[:24].strip("-")
 
 
class VaultManager:
    """
    Manages Azure Key Vault lifecycle and secret operations.
 
    One vault per organization; solo users get a personal vault.
    Uses DefaultAzureCredential which works with:
      - Managed Identity (ACI / App Service in prod)
      - az login (local dev)
      - Environment variables (CI/CD)
    """
 
    def __init__(self, subscription_id: str, resource_group: str, location: str):
        self.subscription_id = subscription_id
        self.resource_group  = resource_group
        self.location        = location
        self.credential      = DefaultAzureCredential()
        self._kv_mgmt        = KeyVaultManagementClient(self.credential, subscription_id)
        self._authz          = AuthorizationManagementClient(self.credential, subscription_id)
 
    # ------------------------------------------------------------------
    # Vault provisioning
    # ------------------------------------------------------------------
 
    def vault_name_for_org(self, org_id: str) -> str:
        return _sanitize_vault_name(f"hlx-org-{str(org_id)[:12]}")
 
    def vault_name_for_user(self, user_id: str) -> str:
        return _sanitize_vault_name(f"hlx-usr-{str(user_id)[:12]}")
 
    def vault_url(self, vault_name: str) -> str:
        return f"https://{vault_name}.vault.azure.net/"
 
    def provision_vault(self, vault_name: str, tenant_id: str) -> str:
        """
        Create a Key Vault if it doesn't exist.
        Returns the vault URI.
        Uses Azure RBAC authorization model (not legacy access policies).
        """
        logger.info("[vault] provisioning vault: %s", vault_name)
 
        params = VaultCreateOrUpdateParameters(
            location=self.location,
            properties=VaultProperties(
                tenant_id=tenant_id,
                sku=Sku(name=SkuName.STANDARD, family="A"),
                enable_rbac_authorization=True,
                enable_soft_delete=True,
                soft_delete_retention_in_days=7,
                # enable_purge_protection intentionally omitted — once enabled it
                # is irreversible, and the ARM API rejects an explicit False on vaults
                # that already have it turned on.
            ),
        )
 
        poller = self._kv_mgmt.vaults.begin_create_or_update(
            self.resource_group, vault_name, params
        )
        vault = poller.result()
        uri = vault.properties.vault_uri
        logger.info("[vault] vault ready: %s → %s", vault_name, uri)

        # Grant the backend's own identity Secrets Officer so it can write secrets.
        # RBAC-enabled vaults give NO automatic access — not even to the creator.
        own_oid = self._own_principal_id()
        self.assign_role(vault_name, own_oid, KEY_VAULT_SECRETS_OFFICER_ROLE)
        logger.info("[vault] granted Secrets Officer to backend identity on %s", vault_name)

        return uri

    def _own_principal_id(self) -> str:
        """Return the OID of the identity the backend is running as."""
        import jwt as pyjwt
        token = self.credential.get_token("https://management.azure.com/.default")
        claims = pyjwt.decode(token.token, options={"verify_signature": False})
        return claims["oid"]

    def _own_tenant_id(self) -> str:
        """Return the tenant ID from the active credential's token."""
        import jwt as pyjwt
        token = self.credential.get_token("https://management.azure.com/.default")
        claims = pyjwt.decode(token.token, options={"verify_signature": False})
        return claims["tid"]

    def assign_role(
        self,
        vault_name: str,
        principal_id: str,
        role_definition_id: str,
    ) -> None:
        """
        Assign a Key Vault RBAC role to a principal (user, group, or managed identity).
 
        role_definition_id: use KEY_VAULT_SECRETS_OFFICER_ROLE or KEY_VAULT_SECRETS_USER_ROLE
        """
        scope = (
            f"/subscriptions/{self.subscription_id}"
            f"/resourceGroups/{self.resource_group}"
            f"/providers/Microsoft.KeyVault/vaults/{vault_name}"
        )
        assignment_name = str(uuid.uuid4())
        role_def_full   = (
            f"/subscriptions/{self.subscription_id}"
            f"/providers/Microsoft.Authorization/roleDefinitions/{role_definition_id}"
        )
 
        self._authz.role_assignments.create(
            scope,
            assignment_name,
            RoleAssignmentCreateParameters(
                role_definition_id=role_def_full,
                principal_id=principal_id,
            ),
        )
        logger.info("[vault] assigned role %s to principal %s on %s",
                    role_definition_id, principal_id, vault_name)
 
    def revoke_all_roles(self, vault_name: str, principal_id: str) -> None:
        """Remove all role assignments for a principal on this vault."""
        scope = (
            f"/subscriptions/{self.subscription_id}"
            f"/resourceGroups/{self.resource_group}"
            f"/providers/Microsoft.KeyVault/vaults/{vault_name}"
        )
        assignments = self._authz.role_assignments.list_for_scope(
            scope, filter=f"principalId eq '{principal_id}'"
        )
        for assignment in assignments:
            self._authz.role_assignments.delete_by_id(assignment.id)
            logger.info("[vault] revoked role assignment %s", assignment.id)
 
    def delete_vault(self, vault_name: str) -> None:
        """Soft-delete the vault. It enters a recoverable state for 90 days."""
        self._kv_mgmt.vaults.delete(self.resource_group, vault_name)
        logger.warning("[vault] soft-deleted vault: %s", vault_name)
 
    # ------------------------------------------------------------------
    # Secret operations
    # ------------------------------------------------------------------
 
    def _client(self, vault_name: str) -> SecretClient:
        return SecretClient(
            vault_url=self.vault_url(vault_name),
            credential=self.credential,
        )
 
    def set_secret(
        self,
        vault_name: str,
        secret_name: str,
        secret_value: str,
        credential_type: str = "generic",
        tags: Optional[dict] = None,
    ) -> None:
        """
        Store a secret. secret_name should be a stable slug (e.g. 'github-token').
        The credential_type is stored as a tag, not in the name.
        secret_value is never logged.
        """
        if credential_type not in CREDENTIAL_TYPES:
            raise ValueError(f"Unknown credential type: {credential_type}")
 
        all_tags = {"credential_type": credential_type, **(tags or {})}
        client = self._client(vault_name)
        client.set_secret(secret_name, secret_value, tags=all_tags)
        logger.info("[vault] secret set: %s in %s (type=%s)", secret_name, vault_name, credential_type)
 
    def get_secret(self, vault_name: str, secret_name: str) -> str:
        """
        Retrieve a secret value. Called by the deployment pipeline at runtime.
        Never call this in a user-facing API response — only expose the name.
        """
        client = self._client(vault_name)
        secret = client.get_secret(secret_name)
        return secret.value  # value is never logged by this method
 
    def get_secret_metadata(self, vault_name: str, secret_name: str) -> dict:
        """Return metadata only — name, type, created_on. Never the value."""
        client = self._client(vault_name)
        try:
            props = client.get_secret(secret_name).properties
            return {
                "name":            secret_name,
                "credential_type": (props.tags or {}).get("credential_type", "unknown"),
                "created_on":      props.created_on.isoformat() if props.created_on else None,
                "updated_on":      props.updated_on.isoformat() if props.updated_on else None,
                "enabled":         props.enabled,
            }
        except ResourceNotFoundError:
            return {}
 
    def list_secrets(self, vault_name: str) -> list[dict]:
        """List all secret metadata in a vault. Values are never included."""
        client = self._client(vault_name)
        results = []
        for prop in client.list_properties_of_secrets():
            results.append({
                "name":            prop.name,
                "credential_type": (prop.tags or {}).get("credential_type", "unknown"),
                "created_on":      prop.created_on.isoformat() if prop.created_on else None,
                "updated_on":      prop.updated_on.isoformat() if prop.updated_on else None,
                "enabled":         prop.enabled,
            })
        return results
 
    def delete_secret(self, vault_name: str, secret_name: str) -> None:
        """Soft-delete a secret. Recoverable for 90 days."""
        client = self._client(vault_name)
        client.begin_delete_secret(secret_name).result()
        logger.info("[vault] deleted secret: %s from %s", secret_name, vault_name)
 
    def rotate_secret(
        self, vault_name: str, secret_name: str, new_value: str
    ) -> None:
        """
        Rotate a secret by overwriting it. Azure Key Vault keeps version history
        automatically — old versions remain recoverable.
        """
        client = self._client(vault_name)
        existing = client.get_secret(secret_name)
        tags = existing.properties.tags or {}
        client.set_secret(secret_name, new_value, tags=tags)
        logger.info("[vault] rotated secret: %s in %s", secret_name, vault_name)