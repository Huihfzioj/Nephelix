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
        import backend.api.models.finops   # registers PowerSchedule, AlertDestination, AnomalyConfig, TTLPolicy
        import backend.api.models.pools    # registers Pool, PoolAssignmentRule, ResourcePoolAssignment
        import backend.api.models.actions  # registers CostAnomaly, ServiceCostAnomaly, RecommendationAction, ActionAuditLog, UnitMetric
        import backend.api.models.views    # registers SavedView, ResourceCountAlert
        from backend.api.models.user import Base as AppBase
        AppBase.metadata.create_all(bind=engine)
    except Exception:
        pass
    # Additive column migrations for existing deployments
    _run_migrations()


def _run_migrations() -> None:
    _MIGRATIONS = [
        # ── Pipeline runs (dashboard persistence) ─────────────────────────
        """CREATE TABLE IF NOT EXISTS pipeline_runs (
            id                    VARCHAR(36) PRIMARY KEY,
            repo_url              VARCHAR(1024) NOT NULL,
            repository_name       VARCHAR(255) NOT NULL,
            org_id                VARCHAR(36),
            user_id               VARCHAR(255) NOT NULL DEFAULT 'api_user',
            cloud_provider        VARCHAR(50) NOT NULL DEFAULT 'aws',
            status                VARCHAR(50) NOT NULL DEFAULT 'pending',
            stage                 VARCHAR(100) NOT NULL DEFAULT 'queued',
            progress              INTEGER NOT NULL DEFAULT 0,
            cost_estimate         FLOAT,
            error                 TEXT,
            artifacts_blob_prefix VARCHAR(512),
            artifact_count        INTEGER NOT NULL DEFAULT 0,
            created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            completed_at          TIMESTAMPTZ
        )""",
        "CREATE INDEX IF NOT EXISTS idx_pipeline_org_status ON pipeline_runs (org_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_pipeline_created_at ON pipeline_runs (created_at)",
        "ALTER TABLE pipeline_runs ADD COLUMN IF NOT EXISTS deployment_status VARCHAR(50)",
        "ALTER TABLE pipeline_runs ADD COLUMN IF NOT EXISTS state_backend_ref VARCHAR(512)",
        "ALTER TABLE pipeline_runs ADD COLUMN IF NOT EXISTS deployment_error TEXT",
        "ALTER TABLE pipeline_runs ADD COLUMN IF NOT EXISTS deployment_outputs TEXT",
        "CREATE INDEX IF NOT EXISTS idx_pipeline_deployment ON pipeline_runs (deployment_status)",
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
            events      JSONB NOT NULL DEFAULT '["budget_exceeded","anomaly_detected","orphan_found","pool_budget_exceeded"]',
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
        # ── Per-pool daily + total expense constraints ────────────────────
        "ALTER TABLE pools ADD COLUMN IF NOT EXISTS daily_budget_usd FLOAT",
        "ALTER TABLE pools ADD COLUMN IF NOT EXISTS total_budget_usd FLOAT",
        # ── Daily budget + alert threshold + last-report cache ──────────
        "ALTER TABLE cloud_accounts ADD COLUMN IF NOT EXISTS daily_budget_usd FLOAT",
        "ALTER TABLE cloud_accounts ADD COLUMN IF NOT EXISTS alert_threshold_pct FLOAT DEFAULT 80.0",
        "ALTER TABLE cloud_accounts ADD COLUMN IF NOT EXISTS last_report_cost_usd FLOAT",
        "ALTER TABLE cloud_accounts ADD COLUMN IF NOT EXISTS last_report_period VARCHAR(32)",
        # ── Configurable anomaly thresholds ──────────────────────────────
        """CREATE TABLE IF NOT EXISTS anomaly_configs (
            id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            account_id    UUID NOT NULL UNIQUE REFERENCES cloud_accounts(id) ON DELETE CASCADE,
            threshold_pct FLOAT NOT NULL DEFAULT 50.0,
            lookback_days INTEGER NOT NULL DEFAULT 7,
            updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""",
        # ── TTL / auto-cleanup policies ───────────────────────────────────
        """CREATE TABLE IF NOT EXISTS ttl_policies (
            id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            account_id     UUID NOT NULL REFERENCES cloud_accounts(id) ON DELETE CASCADE,
            name           VARCHAR(128) NOT NULL,
            resource_type  VARCHAR(64) NOT NULL,
            max_age_hours  INTEGER NOT NULL,
            action         VARCHAR(16) NOT NULL DEFAULT 'notify',
            tag_filter_key VARCHAR(128),
            tag_filter_val VARCHAR(128),
            enabled        BOOLEAN NOT NULL DEFAULT TRUE,
            created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""",
        # ── Persisted cost anomalies with snooze/FP status ───────────────
        """CREATE TABLE IF NOT EXISTS cost_anomalies (
            id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            cloud_account_id  UUID NOT NULL REFERENCES cloud_accounts(id) ON DELETE CASCADE,
            detected_date     VARCHAR(10) NOT NULL,
            actual_cost_usd   FLOAT NOT NULL,
            expected_cost_usd FLOAT NOT NULL,
            deviation_pct     FLOAT NOT NULL,
            status            VARCHAR(16) NOT NULL DEFAULT 'active',
            snooze_until      TIMESTAMPTZ,
            notes             TEXT,
            created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(cloud_account_id, detected_date)
        )""",
        # ── Per-service anomaly detection ────────────────────────────────
        """CREATE TABLE IF NOT EXISTS service_cost_anomalies (
            id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            cloud_account_id  UUID NOT NULL REFERENCES cloud_accounts(id) ON DELETE CASCADE,
            detected_date     VARCHAR(10) NOT NULL,
            service_name      VARCHAR(200) NOT NULL,
            actual_cost_usd   FLOAT NOT NULL,
            expected_cost_usd FLOAT NOT NULL,
            deviation_pct     FLOAT NOT NULL,
            z_score           FLOAT NOT NULL DEFAULT 0.0,
            status            VARCHAR(16) NOT NULL DEFAULT 'active',
            created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(cloud_account_id, detected_date, service_name)
        )""",
        # ── Human-in-the-loop recommendation approval queue ──────────────
        """CREATE TABLE IF NOT EXISTS recommendation_actions (
            id                    UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            cloud_account_id      UUID NOT NULL REFERENCES cloud_accounts(id) ON DELETE CASCADE,
            recommendation_type   VARCHAR(64) NOT NULL,
            resource_id           VARCHAR(512),
            resource_type         VARCHAR(64),
            title                 VARCHAR(256) NOT NULL,
            description           TEXT,
            potential_savings_usd FLOAT,
            status                VARCHAR(16) NOT NULL DEFAULT 'pending',
            snooze_until          TIMESTAMPTZ,
            reviewed_by           UUID,
            reviewed_at           TIMESTAMPTZ,
            created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at            TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""",
        # ── Immutable audit trail ─────────────────────────────────────────
        """CREATE TABLE IF NOT EXISTS action_audit_log (
            id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            performed_by UUID NOT NULL,
            action_type  VARCHAR(64) NOT NULL,
            entity_type  VARCHAR(64) NOT NULL,
            entity_id    VARCHAR(128),
            details      JSONB,
            created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""",
        # ── Unit metrics for cost-per-unit economics ──────────────────────
        """CREATE TABLE IF NOT EXISTS unit_metrics (
            id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            pool_id      UUID NOT NULL REFERENCES pools(id) ON DELETE CASCADE,
            name         VARCHAR(128) NOT NULL,
            value        FLOAT NOT NULL,
            period_month VARCHAR(7) NOT NULL,
            created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(pool_id, name, period_month)
        )""",
        # ── Resource tags cache ───────────────────────────────────────────
        "ALTER TABLE resource_pool_assignments ADD COLUMN IF NOT EXISTS tags JSONB DEFAULT '{}'",
        # ── Saved inventory views ─────────────────────────────────────────
        """CREATE TABLE IF NOT EXISTS saved_views (
            id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id     UUID,
            org_id      UUID,
            name        VARCHAR(128) NOT NULL,
            description VARCHAR(512),
            filters     JSONB NOT NULL DEFAULT '[]',
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""",
        # ── Resource count alerts ─────────────────────────────────────────
        """CREATE TABLE IF NOT EXISTS resource_count_alerts (
            id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id       UUID,
            org_id        UUID,
            name          VARCHAR(128) NOT NULL,
            resource_type VARCHAR(64),
            cloud_type    VARCHAR(32),
            pool_id       UUID,
            threshold     INTEGER NOT NULL,
            operator      VARCHAR(4) NOT NULL DEFAULT 'gt',
            destination   VARCHAR(512) NOT NULL,
            dest_type     VARCHAR(16) NOT NULL DEFAULT 'email',
            enabled       BOOLEAN NOT NULL DEFAULT TRUE,
            last_count    INTEGER,
            last_checked  TIMESTAMPTZ,
            last_fired    TIMESTAMPTZ,
            created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""",
    ]
    try:
        with engine.connect() as conn:
            for stmt in _MIGRATIONS:
                conn.execute(text(stmt))
            conn.commit()
    except Exception as exc:
        logger.warning("Migration skipped: %s", exc)
