"""Explicit transaction boundaries (commit, rollback and read-only transactions)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError

from .exceptions import TransactionError, translate_database_error


@contextmanager
def transaction_scope(engine: Engine) -> Iterator[Connection]:
    """Run a block in a transaction: commit on success, roll back on any error."""
    try:
        with engine.begin() as connection:
            yield connection
    except SQLAlchemyError as exc:
        raise translate_database_error(exc) from exc
    except Exception:
        # engine.begin() has already rolled the transaction back.
        raise


@contextmanager
def readonly_transaction(engine: Engine) -> Iterator[Connection]:
    """Run a block in a PostgreSQL transaction explicitly marked READ ONLY."""
    try:
        with engine.connect() as connection:
            trans = connection.begin()
            try:
                connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                yield connection
            except BaseException:
                trans.rollback()
                raise
            else:
                trans.rollback()
    except SQLAlchemyError as exc:
        raise translate_database_error(exc) from exc


@contextmanager
def transaction(engine: Engine) -> Iterator[Connection]:
    """Backward-friendly alias for :func:`transaction_scope`."""
    with transaction_scope(engine) as connection:
        yield connection


__all__ = ["TransactionError", "readonly_transaction", "transaction", "transaction_scope"]
