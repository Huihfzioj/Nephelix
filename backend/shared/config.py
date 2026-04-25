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
    
    # MySQL Database Configuration
    MYSQL_HOST: str = "localhost"
    MYSQL_PORT: str = "3306"
    MYSQL_USER: str = "root"
    MYSQL_PASSWORD: Optional[str] = None
    MYSQL_DATABASE: str = "nephelix"
    # Optional full SQLAlchemy URL override (e.g. Postgres)
    DATABASE_URL: Optional[str] = None
    NVIDIA_API_KEY: Optional[str] = None

    class Config:
        env_file = str(ENV_FILE)
        extra = "allow"

settings = Settings()