from pydantic_settings import BaseSettings
from pathlib import Path
from typing import Optional

ENV_FILE = Path(__file__).resolve().parent.parent.parent / ".env"

#TODO: change (is deprecated)
class Settings(BaseSettings):
    GITHUB_TOKEN: str
    AZURE_SUBSCRIPTION_ID: str
    GROQ_API_KEY: Optional[str] = None
    GROQ_API_KEY_1: Optional[str] = None
    GROQ_API_KEY_2: Optional[str] = None
    GROQ_API_KEY_3: Optional[str] = None
    SERPER_API_KEY: str
    
    # Azure Storage for policy storage
    AZURE_STORAGE_CONNECTION_STRING: Optional[str] = None
    
    # PostgreSQL Database Configuration
    POSTGRES_HOST: str = "localhost"
    POSTGRES_PORT: str = "5432"
    POSTGRES_USER: str = "postgres"
    POSTGRES_PASSWORD: Optional[str] = None
    POSTGRES_DB: str = "helexia"
    # Optional full SQLAlchemy URL override (set via Key Vault in production)
    DATABASE_URL: Optional[str] = None
    NVIDIA_API_KEY: Optional[str] = None

    # Infracost — pre-deployment cost estimation of generated Terraform.
    # INFRACOST_BINARY_PATH overrides the PATH lookup for the `infracost`
    # executable; INFRACOST_API_KEY is the free Cloud Pricing API key
    # (`infracost auth login`); INFRACOST_PRICING_API_ENDPOINT points at a
    # self-hosted pricing API instead. All optional — estimation is skipped
    # gracefully when unset.
    INFRACOST_BINARY_PATH: Optional[str] = None
    INFRACOST_API_KEY: Optional[str] = None
    INFRACOST_PRICING_API_ENDPOINT: Optional[str] = None
    # Directory where per-repo cost baselines are cached for run-over-run
    # diffs. Defaults to a temp subdir when unset.
    INFRACOST_BASELINE_DIR: Optional[str] = None

    class Config:
        env_file = str(ENV_FILE)
        extra = "allow"

settings = Settings()