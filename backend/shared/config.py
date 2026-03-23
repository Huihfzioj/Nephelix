from pydantic_settings import BaseSettings
from pathlib import Path

ENV_FILE = Path(__file__).resolve().parent.parent.parent / ".env"

class Settings(BaseSettings):
    GITHUB_TOKEN: str

    class Config:
        env_file = str(ENV_FILE)

settings = Settings()