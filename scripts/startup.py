import os
import logging
from azure.identity import ManagedIdentityCredential, DefaultAzureCredential
from azure.keyvault.secrets import SecretClient
 
logger = logging.getLogger()

def load_app_secrets_from_vault() -> dict[str, str]:
    """
    Called once at application startup.
    Loads secrets needed by the app itself (JWT key, DB password, etc.)
    from a designated app-level Key Vault.
 
    The app's Managed Identity must have Key Vault Secrets User role on this vault.
    Never falls back to environment variables for secrets in production.
    """
    vault_name = os.environ["APP_VAULT_NAME"]   # non-secret, fine in env var
    vault_url  = f"https://{vault_name}.vault.azure.net/"
 
    credential = DefaultAzureCredential()        # Managed Identity in prod, az login locally
    client     = SecretClient(vault_url=vault_url, credential=credential)
 
    required_secrets = ["jwt-secret", "postgres-connection-string"]
    optional_secrets = [
        "github-app-private-key",
        "smtp-host", "smtp-port", "smtp-user", "smtp-password", "smtp-from",
    ]

    secrets = {}
    for name in required_secrets:
        try:
            secrets[name] = client.get_secret(name).value
        except Exception as exc:
            logger.error("[startup] failed to load required secret %s: %s", name, exc)
            raise RuntimeError(f"Cannot start without secret: {name}") from exc

    for name in optional_secrets:
        try:
            secrets[name] = client.get_secret(name).value
        except Exception as exc:
            logger.warning("[startup] optional secret %s not found, skipping: %s", name, exc)
 
    logger.info("[startup] loaded %d app secrets from vault", len(secrets))
    return secrets


def wire_app_secrets() -> dict[str, str]:
    """
    Load secrets from the app vault and wire them into the application's
    runtime configuration (env vars / in-memory config).
    """
    secrets = load_app_secrets_from_vault()

    # JWT
    jwt_secret = secrets.get("jwt-secret")
    if jwt_secret:
        # Prefer direct wiring (no env var required)
        try:
            from backend.api.auth.jwt import configure_jwt_secret
            configure_jwt_secret(jwt_secret)
        except Exception:
            # Fallback for contexts where backend package isn't importable yet
            pass
        # Backward-compatible env var path
        os.environ["JWT_SECRET"] = jwt_secret

    # Database
    db_url = secrets.get("postgres-connection-string")
    if db_url:
        # SQLAlchemy 2.x requires "postgresql://" not "postgres://"
        if db_url.startswith("postgres://"):
            db_url = "postgresql://" + db_url[len("postgres://"):]
        os.environ["DATABASE_URL"] = db_url
        from backend.api.db.session import configure_database_url
        configure_database_url(db_url)

    # SMTP — vault names use hyphens; env vars use underscores
    _SMTP_KEYS = ["smtp-host", "smtp-port", "smtp-user", "smtp-password", "smtp-from"]
    for vault_key in _SMTP_KEYS:
        value = secrets.get(vault_key)
        if value:
            env_key = vault_key.upper().replace("-", "_")   # e.g. smtp-host → SMTP_HOST
            os.environ[env_key] = value

    return secrets