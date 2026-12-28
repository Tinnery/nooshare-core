"""Central configuration — the single reader of .env.

Credential discipline (ADR-0007): real values live only in .env (gitignored).
.env.example is the committed template. alembic.ini and code never contain URLs.
"""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # Runtime
    warehouse_environment: str = "development"
    warehouse_log_level: str = "INFO"

    # PostgreSQL (assembled into a URL — components, not one opaque string)
    warehouse_pg_host: str = "127.0.0.1"
    warehouse_pg_port: int = 5432
    warehouse_pg_database: str = "nooshare_dev"
    warehouse_pg_user: str = "travis"
    warehouse_pg_password: str = ""

    # API authentication (empty = disabled, dev only)
    warehouse_api_secret_key: str = ""

    @property
    def database_url(self) -> str:
        """SQLAlchemy 2.x + psycopg3 driver URL."""
        auth = f"{self.warehouse_pg_user}:{self.warehouse_pg_password}@"
        return (
            f"postgresql+psycopg://{auth}"
            f"{self.warehouse_pg_host}:{self.warehouse_pg_port}"
            f"/{self.warehouse_pg_database}"
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()


# Back-compat constant used by cli.py logging bootstrap
LOG_LEVEL = get_settings().warehouse_log_level
