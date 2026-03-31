from pydantic_settings import BaseSettings
from pathlib import Path

ENV_FILE = Path(__file__).resolve().parent.parent.parent / ".env"

#TODO: change (is deprecated)
class Settings(BaseSettings):
    GITHUB_TOKEN: str
    AZURE_SUBSCRIPTION_ID: str
    GROQ_API_KEY: str
    SERPER_API_KEY: str

    class Config:
        env_file = str(ENV_FILE)

settings = Settings()