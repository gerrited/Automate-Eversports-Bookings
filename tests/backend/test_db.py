import pytest

import backend.db as db


@pytest.fixture
def create_engine(mocker, monkeypatch):
    monkeypatch.setattr(db, "_engine", None)
    monkeypatch.setattr(db, "_pool_size", None, raising=False)
    return mocker.patch("backend.db.create_engine")


def test_configure_pool_gilt_fuer_postgres(create_engine, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://x/y")
    db.configure_pool(30)
    db._get_engine()
    assert create_engine.call_args.kwargs["pool_size"] == 30


def test_configure_pool_laesst_sqlite_unveraendert(create_engine, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "sqlite:///x.db")
    db.configure_pool(30)
    db._get_engine()
    assert "pool_size" not in create_engine.call_args.kwargs


def test_ohne_configure_pool_gilt_der_standardpool(create_engine, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://x/y")
    db._get_engine()
    assert "pool_size" not in create_engine.call_args.kwargs
