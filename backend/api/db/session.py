import logging
import os
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker, declarative_base
from backend.shared.config import settings

logger = logging.getLogger(__name__)


def _resolve_database_url() -> str:
    return (
        settings.DATABASE_URL
        or os.getenv("DATABASE_URL")
        or (
            f"postgresql+psycopg2://{settings.POSTGRES_USER}:"
            f"{settings.POSTGRES_PASSWORD}@{settings.POSTGRES_HOST}:"
            f"{settings.POSTGRES_PORT}/{settings.POSTGRES_DB}"
        )
    )


def _make_engine(url: str):
    return create_engine(url, echo=False, pool_pre_ping=True, pool_recycle=3600)


DATABASE_URL = _resolve_database_url()
engine = _make_engine(DATABASE_URL)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def configure_database_url(url: str) -> None:
    """Re-wire the engine and session factory at runtime (called after Key Vault load)."""
    global DATABASE_URL, engine, SessionLocal
    DATABASE_URL = url
    engine = _make_engine(url)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
# Declarative base for ORM models
Base = declarative_base()

def get_db():
    """Dependency injection for database sessions in FastAPI."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

def init_db():
    """Initialize database by creating all tables."""
    from sqlalchemy import text
    Base.metadata.create_all(bind=engine)
    try:
        import backend.api.models.cloud   # registers CloudAccount
        import backend.api.models.finops  # registers PowerSchedule, AlertDestination
        import backend.api.models.pools   # registers Pool, PoolAssignmentRule, ResourcePoolAssignment
        from backend.api.models.user import Base as AppBase
        AppBase.metadata.create_all(bind=engine)
    except Exception:
        pass
    # Additive column migrations for existing deployments
    _run_migrations()


def _run_migrations() -> None:
    _MIGRATIONS = [
        "ALTER TABLE cloud_accounts ADD COLUMN IF NOT EXISTS monthly_budget_usd FLOAT",
        """CREATE TABLE IF NOT EXISTS power_schedules (
            id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            account_id       UUID NOT NULL REFERENCES cloud_accounts(id) ON DELETE CASCADE,
            name             VARCHAR(128) NOT NULL,
            start_time       VARCHAR(8),
            stop_time        VARCHAR(8),
            days_of_week     JSONB NOT NULL DEFAULT '[0,1,2,3,4]',
            timezone         VARCHAR(64) NOT NULL DEFAULT 'UTC',
            enabled          BOOLEAN NOT NULL DEFAULT TRUE,
            resource_tag_key VARCHAR(128),
            resource_tag_val VARCHAR(128),
            created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""",
        """CREATE TABLE IF NOT EXISTS alert_destinations (
            id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            account_id  UUID NOT NULL REFERENCES cloud_accounts(id) ON DELETE CASCADE,
            type        VARCHAR(16) NOT NULL,
            destination VARCHAR(512) NOT NULL,
            events      JSONB NOT NULL DEFAULT '["budget_exceeded","anomaly_detected","orphan_found"]',
            enabled     BOOLEAN NOT NULL DEFAULT TRUE,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""",
        """CREATE TABLE IF NOT EXISTS pools (
            id                 UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            name               VARCHAR(128) NOT NULL,
            description        VARCHAR(512),
            user_id            UUID,
            org_id             UUID,
            parent_id          UUID REFERENCES pools(id) ON DELETE SET NULL,
            monthly_budget_usd FLOAT,
            color              VARCHAR(16) DEFAULT '#6366f1',
            created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""",
        """CREATE TABLE IF NOT EXISTS pool_assignment_rules (
            id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            pool_id      UUID NOT NULL REFERENCES pools(id) ON DELETE CASCADE,
            rule_type    VARCHAR(32) NOT NULL,
            tag_key      VARCHAR(128),
            tag_value    VARCHAR(128),
            account_id   UUID,
            cloud_type   VARCHAR(32),
            name_pattern VARCHAR(256),
            priority     INTEGER NOT NULL DEFAULT 100,
            created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""",
        """CREATE TABLE IF NOT EXISTS resource_pool_assignments (
            id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            pool_id          UUID NOT NULL REFERENCES pools(id) ON DELETE CASCADE,
            cloud_account_id UUID NOT NULL REFERENCES cloud_accounts(id) ON DELETE CASCADE,
            resource_id      VARCHAR(512) NOT NULL,
            resource_type    VARCHAR(64) NOT NULL,
            resource_name    VARCHAR(256),
            assigned_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            assigned_by      VARCHAR(64) NOT NULL DEFAULT 'manual',
            cost_usd         FLOAT
        )""",
    ]
    try:
        with engine.connect() as conn:
            for stmt in _MIGRATIONS:
                conn.execute(text(stmt))
            conn.commit()
    except Exception as exc:
        logger.warning("Migration skipped: %s", exc)
