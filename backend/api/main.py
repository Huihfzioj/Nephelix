import logging
import os
from contextlib import asynccontextmanager
 
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
 
from backend.api.db.session import init_db
from backend.api.routers.auth import router as auth_router
from backend.api.routers.pipeline import router as pipeline_router
from backend.api.routers.policies import router as policies_router
from backend.api.routers.credentials import router as credentials_router
from backend.api.routers.organizations import org_router as organizations_router
from backend.api.routers.costs import router as costs_router
from backend.api.routers.schedules import router as schedules_router
from backend.api.routers.alerts import router as alerts_router
from backend.api.routers.pools import router as pools_router
from backend.api.routers.ttl import router as ttl_router
from backend.api.routers.booking import router as booking_router
 
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s — %(message)s",
)
logger = logging.getLogger(__name__)
 
 
@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Runs once on startup before any request is served.
    Loads secrets from Key Vault and initialises the DB.
    If APP_VAULT_NAME is not set, falls back to JWT_SECRET env var
    so local dev without Azure works without modification.
    """
    # ── Secret loading ────────────────────────────────────────────────
    vault_name = os.environ.get("APP_VAULT_NAME")
 
    if vault_name:
        logger.info("[startup] APP_VAULT_NAME=%s — loading secrets from Key Vault", vault_name)
        try:
            from scripts.startup import wire_app_secrets
            wire_app_secrets()
            logger.info("[startup] secrets loaded from Key Vault")
        except Exception as exc:
            logger.error("[startup] Key Vault load failed: %s", exc)
            raise RuntimeError(
                f"Cannot start: failed to load secrets from vault '{vault_name}'. "
                "Check that APP_VAULT_NAME is correct and your identity has "
                "'Key Vault Secrets User' on the vault."
            ) from exc
    else:
        # Local dev fallback — wire JWT_SECRET directly if set
        jwt_secret = os.environ.get("JWT_SECRET")
        if jwt_secret:
            logger.info("[startup] APP_VAULT_NAME not set — using JWT_SECRET env var (dev mode)")
            try:
                from backend.api.auth.jwt import configure_jwt_secret
                configure_jwt_secret(jwt_secret)
            except Exception as exc:
                logger.warning("[startup] configure_jwt_secret failed: %s", exc)
        else:
            logger.warning(
                "[startup] Neither APP_VAULT_NAME nor JWT_SECRET is set. "
                "All authenticated endpoints will return 'JWT secret not configured'."
            )
 
    # ── Database ──────────────────────────────────────────────────────
    try:
        init_db()
        logger.info("[startup] database initialised")
    except Exception as exc:
        logger.warning("[startup] database init failed: %s", exc)
 
    yield  # app is now running and serving requests
 
    # ── Shutdown (nothing to clean up yet) ───────────────────────────
    logger.info("[shutdown] bye")
 
 
app = FastAPI(title="Nephelix", version="0.1.0", lifespan=lifespan)
 
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
 
app.include_router(auth_router)
app.include_router(pipeline_router)
app.include_router(policies_router)
app.include_router(credentials_router)
app.include_router(organizations_router)
app.include_router(costs_router)
app.include_router(schedules_router)
app.include_router(alerts_router)
app.include_router(pools_router)
app.include_router(ttl_router)
app.include_router(booking_router)
 
 
@app.get("/api/v1/health")
async def health():
    return {"status": "ok", "service": "nephelix"}