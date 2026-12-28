"""FastAPI dependency injection — guarded, read-only DB session factory."""

from collections.abc import Generator

from sqlalchemy import event
from sqlalchemy.orm import Session, sessionmaker

from nooshare_core.warehouse.config import get_settings
from nooshare_core.warehouse.database.engine import create_db_engine

_settings = get_settings()
_engine = create_db_engine(_settings.postgres, pool_pre_ping=True)


@event.listens_for(_engine, "connect")
def _set_api_session_read_only(dbapi_connection, connection_record) -> None:
    """The HTTP API is read-only in every environment."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("SET SESSION default_transaction_read_only = on")
        dbapi_connection.commit()
    finally:
        cursor.close()


_SessionLocal = sessionmaker(bind=_engine, autocommit=False, autoflush=False)


def get_db() -> Generator[Session, None, None]:
    """Yield a read-only DB session per request."""
    db = _SessionLocal()
    try:
        yield db
    finally:
        db.close()
