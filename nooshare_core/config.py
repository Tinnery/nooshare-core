"""统一配置管理 — 从环境变量加载所有凭据和连接参数。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# ---------------------------------------------------------------------------
# 身份常量 — 单一来源
# ---------------------------------------------------------------------------

DEV_DATABASE = "nooshare_dev"
PRIMARY_DATABASE = "nooshare"
DATABASE_BY_ENV = {"dev": DEV_DATABASE, "primary": PRIMARY_DATABASE}
TEST_DATABASE_PREFIX = "nooshare_test_"
AUDIT_DATABASES = frozenset({"nooshare_stable", "nooshare_validation"})
EXECUTOR_DATABASES = frozenset((*DATABASE_BY_ENV.values(), *AUDIT_DATABASES))
EXPECTED_DATABASE = DEV_DATABASE
"""Default target for the legacy development-only execution entry point."""
"""Legacy name for the unique primary database; runtime selection uses NOOSHARE_ENV."""

EXPECTED_USER = "nooshare"
"""执行器请求必须使用的角色名称。"""


class PostgresConfig(BaseSettings):
    """PostgreSQL target selected only through NOOSHARE_ENV.

    Long-lived targets are dev -> nooshare_dev and primary -> nooshare.
    Test is reserved for explicitly named disposable nooshare_test_* databases.
    PGDATABASE is intentionally not a target selector.
    """

    model_config = SettingsConfigDict(env_prefix="", populate_by_name=True)

    environment: Literal["dev", "primary", "test", "audit"] = Field(validation_alias="NOOSHARE_ENV")
    host: str = Field(default="localhost", validation_alias="PGHOST")
    port: int = Field(default=5432, validation_alias="PGPORT")
    user: str = Field(default="nooshare", validation_alias="PGUSER")
    password: str = Field(default="", validation_alias="PGPASSWORD", repr=False)
    database: str = Field(default="", validation_alias="NOOSHARE_TEST_DATABASE")
    audit_database: str = Field(default="", validation_alias="NOOSHARE_AUDIT_DATABASE", repr=False)
    connect_timeout: int = Field(default=10, validation_alias="PGCONNECT_TIMEOUT")
    primary_write_authorized: bool = Field(default=False, validation_alias="NOOSHARE_PRIMARY_WRITE_AUTHORIZED")
    primary_write_confirmation: str = Field(default="", validation_alias="NOOSHARE_CONFIRM_PRIMARY_WRITE", repr=False)
    dev_ddl_authorized: bool = Field(default=False, validation_alias="NOOSHARE_DEV_DDL_AUTHORIZED")
    dev_ddl_confirmation: str = Field(default="", validation_alias="NOOSHARE_CONFIRM_DEV_DDL", repr=False)

    @model_validator(mode="after")
    def validate_database_target(self) -> "PostgresConfig":
        if self.environment in DATABASE_BY_ENV:
            expected = DATABASE_BY_ENV[self.environment]
            if self.database and self.database != expected:
                raise ValueError(f"NOOSHARE_ENV={self.environment!r} selects {expected!r}; database override is not allowed")
            if self.audit_database:
                raise ValueError("NOOSHARE_AUDIT_DATABASE is only valid for NOOSHARE_ENV='audit'")
            self.database = expected
        elif self.environment == "test":
            if self.audit_database:
                raise ValueError("NOOSHARE_AUDIT_DATABASE is not valid for NOOSHARE_ENV='test'")
            if not self.database.startswith(TEST_DATABASE_PREFIX) or self.database == TEST_DATABASE_PREFIX:
                raise ValueError(f"test environment requires an explicit non-empty {TEST_DATABASE_PREFIX!r} database")
        elif self.environment == "audit":
            if self.audit_database not in AUDIT_DATABASES:
                raise ValueError("audit environment requires an explicit allowlisted NOOSHARE_AUDIT_DATABASE")
            # Pydantic revalidates nested BaseSettings defaults. On that pass,
            # database already contains the normalized audit target; accept only
            # that exact value and reject any conflicting test-database override.
            if self.database and self.database != self.audit_database:
                raise ValueError("NOOSHARE_TEST_DATABASE cannot override the audit database target")
            self.database = self.audit_database
        if not self.database:
            raise ValueError("PostgreSQL database target is not configured")
        return self

    @property
    def primary_write_is_authorized(self) -> bool:
        """Require both an authorization signal and an exact target confirmation."""
        return (self.environment == "primary" and self.primary_write_authorized and self.primary_write_confirmation == PRIMARY_DATABASE)

    @property
    def dev_ddl_is_authorized(self) -> bool:
        return (
            self.environment == "dev"
            and self.dev_ddl_authorized
            and self.dev_ddl_confirmation == DEV_DATABASE
        )

    @property
    def migration_write_is_authorized(self) -> bool:
        if self.environment == "test":
            return True
        if self.environment == "dev":
            return self.dev_ddl_is_authorized
        if self.environment == "primary":
            return self.primary_write_is_authorized
        return False

    @property
    def dsn(self) -> str:
        return f"postgresql://{self.user}:{self.password}@{self.host}:{self.port}/{self.database}"

    def psycopg_kwargs(self) -> dict[str, Any]:
        """返回可直接传给 psycopg.connect(**...) 的连接参数。"""
        kwargs: dict[str, Any] = {"host": self.host, "port": self.port, "user": self.user, "password": self.password or None, "dbname": self.database}
        if self.connect_timeout > 0:
            kwargs["connect_timeout"] = self.connect_timeout
        return kwargs

    def sqlalchemy_url(self) -> str:
        """Return the SQLAlchemy DSN for the Warehouse database layer.

        Kept as a string builder on the configuration value; SQLAlchemy itself
        is imported only inside Warehouse (the single database implementation).
        """
        from urllib.parse import quote

        user = quote(self.user, safe="")
        auth = f"{user}:{quote(self.password, safe='')}" if self.password else user
        return (
            f"postgresql+psycopg://{auth}@{self.host}:{self.port}/{self.database}"
        )

    def safe_summary(self) -> dict[str, Any]:
        """用于输出/日志的非敏感配置摘要。"""
        return {"environment": self.environment, "host_configured": bool(self.host), "port_configured": 1 <= self.port <= 65535, "user_configured": bool(self.user), "database_configured": bool(self.database), "password_configured": bool(self.password)}

class RustFSConfig(BaseSettings):
    """RustFS (S3 兼容) 连接配置。"""

    model_config = SettingsConfigDict(env_prefix="RUSTFS_")

    endpoint: str = "http://localhost:9000"
    access_key: str = Field(default="", repr=False)
    secret_key: str = Field(default="", repr=False)
    bucket: str = "nooshare"
    region: str = "us-east-1"
    verify_ssl: bool = True
    connect_timeout: float = 10.0
    read_timeout: float = 60.0
    addressing_style: str = "path"

    def safe_summary(self) -> dict[str, Any]:
        return {
            "endpoint_configured": bool(self.endpoint),
            "bucket_configured": bool(self.bucket),
            "region_configured": bool(self.region),
            "access_key_configured": bool(self.access_key),
            "secret_key_configured": bool(self.secret_key),
        }


class Settings(BaseSettings):
    """NooShare Core 全局配置根。"""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    postgres: PostgresConfig = Field(default_factory=PostgresConfig)
    rustfs: RustFSConfig = Field(default_factory=RustFSConfig)


def load_settings() -> Settings:
    """加载并返回全局配置。"""
    return Settings()
