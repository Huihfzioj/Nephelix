import os
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, declarative_base
from backend.shared.config import settings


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
    Base.metadata.create_all(bind=engine)
    # Models that share the user.py declarative base (users, orgs, cloud_accounts, etc.)
    try:
        import backend.api.models.cloud  # registers CloudAccount with the base
        from backend.api.models.user import Base as AppBase
        AppBase.metadata.create_all(bind=engine)
    except Exception:
        pass
