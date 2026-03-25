from pydantic_settings import BaseSettings
from typing import Optional

class Settings(BaseSettings):
    SERPER_API_KEY: Optional[str] = None

    class Config:
        env_file = "../../.env"

settings = Settings()