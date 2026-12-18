"""Database engine and sessions, built lazily from DATABASE_URL."""

from contextlib import contextmanager

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

import app.config as config

_engine = None
_session_factory = None


def get_engine():
    global _engine
    if _engine is None:
        _engine = create_engine(config.database_url(), connect_args={"prepare_threshold": None})
    return _engine


@contextmanager
def db_session():
    """One session per use; commits on success, rolls back on error."""
    global _session_factory
    if _session_factory is None:
        _session_factory = sessionmaker(bind=get_engine())

    session = _session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()