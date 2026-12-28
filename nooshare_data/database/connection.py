"""Connection scope management."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError

from .exceptions import translate_database_error


@contextmanager
def connection_scope(engine: Engine) -> Iterator[Connection]:
    """Yield a pooled connection and always return it to the pool on exit."""
    try:
        with engine.connect() as connection:
            yield connection
    except SQLAlchemyError as exc:
        raise translate_database_error(exc) from exc
