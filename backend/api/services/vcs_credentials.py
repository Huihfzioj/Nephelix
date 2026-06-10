"""Resolve the GitHub token a pipeline run should use.

Tokens are stored as secrets in the run owner's Key Vault (org vault, else the
user's personal vault), tagged `credential_type=github_token`. The wizard lets
the operator pick one at pipeline config when several exist; the chosen secret
NAME (never the value) travels on `PipelineConfig.github_token_ref`, and this
module exchanges it for the actual token at runtime.

Everything here degrades gracefully: when no vault / no token / Azure isn't
reachable (e.g. local dev), it falls back to the process-wide
`settings.GITHUB_TOKEN`, so existing behaviour is preserved.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Optional

logger = logging.getLogger(__name__)

_GITHUB_CREDENTIAL_TYPE = "github_token"


def _vault_manager():
    """Construct a VaultManager from env, mirroring the FinOps agent. Returns
    None when the Azure deps/config aren't available."""
    try:
        from backend.api.core.vault import VaultManager
        from backend.shared.config import settings
        return VaultManager(
            settings.AZURE_SUBSCRIPTION_ID,
            os.environ.get("VAULT_RESOURCE_GROUP", "nephelix-vaults-rg"),
            os.environ.get("AZURE_LOCATION", "eastus"),
        )
    except Exception as exc:
        logger.info("[vcs-creds] vault manager unavailable: %s", exc)
        return None


def _resolve_vault_name(user_id: str, org_id: str, db) -> Optional[str]:
    """The vault that owns this run's secrets: the org vault when org-scoped,
    else the user's personal vault. None when neither has one provisioned."""
    from backend.api.models.user import Organization, User

    if org_id:
        org = db.query(Organization).filter_by(id=org_id).first()
        if org and org.vault_name:
            return org.vault_name
        return None
    if user_id:
        user = db.query(User).filter_by(id=user_id).first()
        if user and user.personal_vault_name:
            return user.personal_vault_name
    return None


def list_github_tokens(user_id: str = "", org_id: str = "") -> list[dict]:
    """List the GitHub-token secrets available to this user/org (metadata only —
    NEVER values). Each item: {name, created_on, updated_on}. Empty on any
    failure or when no vault/tokens exist."""
    user_id = (user_id or "").strip()
    org_id = (org_id or "").strip()
    if not user_id and not org_id:
        return []

    vault = _vault_manager()
    if vault is None:
        return []

    try:
        from backend.api.db.session import SessionLocal
        db = SessionLocal()
        try:
            vault_name = _resolve_vault_name(user_id, org_id, db)
        finally:
            db.close()
        if not vault_name:
            return []

        return [
            {
                "name": s["name"],
                "created_on": s.get("created_on"),
                "updated_on": s.get("updated_on"),
            }
            for s in vault.list_secrets(vault_name)
            if s.get("credential_type") == _GITHUB_CREDENTIAL_TYPE
            and s.get("enabled", True)
        ]
    except Exception as exc:
        logger.info("[vcs-creds] listing github tokens failed: %s", exc)
        return []


def resolve_github_token(user_id: str = "", org_id: str = "",
                         ref: str = "") -> str:
    """Return the actual GitHub token for a run.

    When `ref` (a vault secret name) is given and the owner's vault is
    reachable, fetch that secret. Otherwise — no ref, no vault, or any error —
    fall back to the process-wide `settings.GITHUB_TOKEN`. Never raises; never
    logs the token.
    """
    from backend.shared.config import settings
    fallback = settings.GITHUB_TOKEN

    ref = (ref or "").strip()
    if not ref:
        return fallback

    vault = _vault_manager()
    if vault is None:
        return fallback

    try:
        from backend.api.db.session import SessionLocal
        db = SessionLocal()
        try:
            vault_name = _resolve_vault_name(user_id, org_id, db)
        finally:
            db.close()
        if not vault_name:
            logger.info("[vcs-creds] no vault for run owner — using default token")
            return fallback
        token = vault.get_secret(vault_name, ref)
        if token:
            logger.info("[vcs-creds] using github token '%s' from vault", ref)
            return token
        return fallback
    except Exception as exc:
        logger.warning("[vcs-creds] could not resolve token '%s' (%s) — using default",
                       ref, exc)
        return fallback


# ── External-dependency connection strings (vault-backed) ─────────────────────

def store_external_secret(user_id: str, org_id: str, run_id: str,
                          env_var: str, value: str) -> Optional[str]:
    """Store an EXTERNAL dependency's connection string in the run owner's Key
    Vault and return the secret NAME (a checkpoint-safe reference), or None when
    there's no vault / it couldn't be stored (caller then falls back to the
    process-local registry). The value is never logged."""
    if not value or not env_var:
        return None
    vault = _vault_manager()
    if vault is None:
        return None
    try:
        from backend.api.db.session import SessionLocal
        db = SessionLocal()
        try:
            vault_name = _resolve_vault_name(user_id, org_id, db)
        finally:
            db.close()
        if not vault_name:
            return None
        safe_env = re.sub(r"[^A-Za-z0-9-]", "-", env_var)[:40].strip("-") or "secret"
        secret_name = f"nephelix-ext-{run_id}-{safe_env}"[:127]
        vault.set_secret(vault_name, secret_name, value, credential_type="generic")
        logger.info("[vcs-creds] stored external secret '%s' in vault", secret_name)
        return secret_name
    except Exception as exc:
        logger.warning("[vcs-creds] could not store external secret for %s: %s",
                       env_var, exc)
        return None


def resolve_external_secrets(user_id: str, org_id: str,
                             refs: dict[str, str]) -> dict[str, str]:
    """Resolve {env_var: vault_secret_name} → {env_var: value} from the owner's
    vault. Best-effort: a ref that can't be read is skipped. {} when no vault."""
    if not refs:
        return {}
    vault = _vault_manager()
    if vault is None:
        return {}
    try:
        from backend.api.db.session import SessionLocal
        db = SessionLocal()
        try:
            vault_name = _resolve_vault_name(user_id, org_id, db)
        finally:
            db.close()
        if not vault_name:
            return {}
        out: dict[str, str] = {}
        for env_var, ref in refs.items():
            try:
                v = vault.get_secret(vault_name, ref)
                if v:
                    out[env_var] = v
            except Exception as exc:
                logger.info("[vcs-creds] could not read external secret '%s': %s", ref, exc)
        return out
    except Exception as exc:
        logger.warning("[vcs-creds] resolve_external_secrets failed: %s", exc)
        return {}


def delete_external_secrets(user_id: str, org_id: str, refs: dict[str, str]) -> None:
    """Best-effort cleanup of a run's external secrets from the vault (called on
    teardown). Never raises."""
    if not refs:
        return
    vault = _vault_manager()
    if vault is None:
        return
    try:
        from backend.api.db.session import SessionLocal
        db = SessionLocal()
        try:
            vault_name = _resolve_vault_name(user_id, org_id, db)
        finally:
            db.close()
        if not vault_name:
            return
        for ref in refs.values():
            try:
                vault.delete_secret(vault_name, ref)
            except Exception:
                pass
    except Exception:
        pass
