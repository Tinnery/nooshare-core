"""统一配置管理 — 从环境变量加载所有凭据和连接参数。"""

from __future__ import annotations

from typing import Any

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


# ---------------------------------------------------------------------------
# 身份常量 — 单一来源
# ---------------------------------------------------------------------------

EXPECTED_DATABASE = "nooshare"
"""执行器请求必须针对的数据库名称。"""

EXPECTED_USER = "nooshare"
"""执行器请求必须使用的角色名称。"""


class StunnelConfig(BaseSettings):
    """stunnel 内网穿透配置。"""

    model_config = SettingsConfigDict(env_prefix="STUNNEL_")

    host: str = "88.151.32.6"
    port: int = 27002
    psk_identity: str = "k-ci"
    psk_key: str = ""
    pg_sni: str = "pg.noos.com"
    rustfs_sni: str = "rustfs.noos.com"

    # 本地监听端口（stunnel client 模式）
    local_pg_port: int = 15432
    local_rustfs_port: int = 19000

    @property
    def psk_line(self) -> str:
        """生成 stunnel PSK 文件的一行：identity:key"""
        return f"{self.psk_identity}:{self.psk_key}"


class PostgresConfig(BaseSettings):
    """PostgreSQL 连接配置。

    环境变量使用标准 libpq 名称（PGHOST / PGPORT / PGUSER / PGPASSWORD / PGDATABASE），
    与 psycopg 和 CI workflow 保持一致。
    """

    model_config = SettingsConfigDict(env_prefix="", populate_by_name=True)

    host: str = Field(default="localhost", validation_alias="PGHOST")
    port: int = Field(default=5432, validation_alias="PGPORT")
    user: str = Field(default="nooshare", validation_alias="PGUSER")
    password: str = Field(default="", validation_alias="PGPASSWORD")
    database: str = Field(default="nooshare", validation_alias="PGDATABASE")

    @property
    def dsn(self) -> str:
        return f"postgresql://{self.user}:{self.password}@{self.host}:{self.port}/{self.database}"

    def psycopg_kwargs(self) -> dict[str, Any]:
        """返回可直接传给 psycopg.connect(**...) 的连接参数。"""
        return {
            "host": self.host,
            "port": self.port,
            "user": self.user,
            "password": self.password or None,
            "dbname": self.database,
        }


class RustFSConfig(BaseSettings):
    """RustFS (S3 兼容) 连接配置。"""

    model_config = SettingsConfigDict(env_prefix="RUSTFS_")

    endpoint: str = "http://localhost:9000"
    access_key: str = ""
    secret_key: str = ""
    bucket: str = "nooshare"


class Settings(BaseSettings):
    """NooShare Data 全局配置根。"""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    stunnel: StunnelConfig = Field(default_factory=StunnelConfig)
    postgres: PostgresConfig = Field(default_factory=PostgresConfig)
    rustfs: RustFSConfig = Field(default_factory=RustFSConfig)


def load_settings() -> Settings:
    """加载并返回全局配置。"""
    return Settings()
