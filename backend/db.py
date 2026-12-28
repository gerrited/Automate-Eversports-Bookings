import os
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, DeclarativeBase, Session
from typing import Generator

class Base(DeclarativeBase):
    pass


_engine = None
_session_factory = None
_pool_size = None


def configure_pool(pool_size: int) -> None:
    """Poolgröße für PostgreSQL festlegen; muss vor der ersten Session laufen."""
    global _pool_size
    _pool_size = pool_size


def _get_engine():
    global _engine
    if _engine is None:
        url = os.environ["DATABASE_URL"]
        kwargs = {"connect_args": {"check_same_thread": False}} if url.startswith("sqlite") else {}
        if _pool_size is not None and not url.startswith("sqlite"):
            kwargs["pool_size"] = _pool_size
        _engine = create_engine(url, pool_pre_ping=True, **kwargs)
    return _engine


def _get_session_factory():
    global _session_factory
    if _session_factory is None:
        _session_factory = sessionmaker(autocommit=False, autoflush=False, bind=_get_engine())
    return _session_factory


def get_db() -> Generator[Session, None, None]:
    db = _get_session_factory()()
    try:
        yield db
    finally:
        db.close()


def SessionLocal() -> Session:
    """Used by the worker to create a session directly outside of FastAPI DI."""
    return _get_session_factory()()
