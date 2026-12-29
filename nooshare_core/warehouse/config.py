"""Non-database Warehouse runtime and API settings.

PostgreSQL target selection and credentials are owned by
:mod:`nooshare_core.config`. This module intentionally contains no parallel
database URL, host, user, password, or database-name configuration.
"""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    warehouse_log_level: str = "INFO"
    warehouse_api_secret_key: str = ""


@lru_cache
def get_settings() -> Settings:
    return Settings()


# Back-compat constant used by cli.py logging bootstrap.
LOG_LEVEL = get_settings().warehouse_log_level
