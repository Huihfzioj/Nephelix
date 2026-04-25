import os
from fastapi import Depends
from sqlalchemy.orm import Session
from backend.api.core.vault import VaultManager
from backend.api.db.session import get_db
from backend.api.services.organizations import OrgService
from backend.api.services.credentials import CredentialService


def get_vault_manager() -> VaultManager:
    subscription_id = os.environ["AZURE_SUBSCRIPTION_ID"]
    resource_group = os.environ.get("VAULT_RESOURCE_GROUP") or os.environ.get("AZURE_RESOURCE_GROUP") or "nephelix-vaults-rg"
    location = os.environ.get("AZURE_LOCATION", "austriaeast")
    return VaultManager(
        subscription_id=subscription_id,
        resource_group=resource_group,
        location=location,
    )


def get_org_service(
    db: Session = Depends(get_db),
    vault: VaultManager = Depends(get_vault_manager),
) -> OrgService:
    tenant_id = os.environ["AZURE_TENANT_ID"]
    return OrgService(db=db, vault_manager=vault, tenant_id=tenant_id)


def get_credential_service(
    db: Session = Depends(get_db),
    vault: VaultManager = Depends(get_vault_manager),
) -> CredentialService:
    return CredentialService(vault_manager=vault, db=db)

