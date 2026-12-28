"""SQLAlchemy Session factory and scope management."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from .exceptions import translate_database_error


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Create the shared Session factory for an Engine."""
    return sessionmaker(bind=engine, class_=Session, expire_on_commit=False, autoflush=False)


@contextmanager
def session_scope(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    """Yield a Session in a transaction, commit on success and roll back on error."""
    session = session_factory()
    try:
        with session.begin():
            yield session
    except SQLAlchemyError as exc:
        raise translate_database_error(exc) from exc
    finally:
        session.close()
