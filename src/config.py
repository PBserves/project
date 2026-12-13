"""Runtime configuration shared by the API and worker processes."""

import os
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel, Field


class Settings(BaseModel):
    database_url: str = "postgresql://marketing:marketing@127.0.0.1:5432/marketing"
    database_pool_min: int = Field(default=1, ge=0)
    database_pool_max: int = Field(default=16, ge=2)
    log_directory: Path = Path("logs")
    log_level: str = "INFO"
    session_hours: int = Field(default=12, ge=1, le=168)
    auth_rate_limit: int = Field(default=20, ge=1)
    login_rate_limit: int = Field(default=8, ge=1)
    worker_concurrency: int = Field(default=8, ge=1, le=128)
    worker_poll_seconds: float = Field(default=0.5, gt=0)
    worker_lease_seconds: int = Field(default=60, ge=15)
    heartbeat_seconds: int = Field(default=5, ge=1, le=30)
    heartbeat_timeout_seconds: int = Field(default=30, ge=5)


@lru_cache
def get_settings() -> Settings:
    load_dotenv()
    return Settings.model_validate(
        {
            name: os.environ[name.upper()]
            for name in Settings.model_fields
            if name.upper() in os.environ
        }
    )
