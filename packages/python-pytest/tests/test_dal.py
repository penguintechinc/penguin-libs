"""Tests for penguin_pytest.dal fixtures."""

from __future__ import annotations

import importlib.util
import sys
import types
from typing import Any

import pytest
from sqlalchemy import Engine, MetaData, text


@pytest.fixture
def _ensure_penguin_dal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Inject a minimal ``penguin_dal.db.DB`` stub when ``penguin_dal`` is absent."""
    if importlib.util.find_spec("penguin_dal") is not None:
        return
    pkg = types.ModuleType("penguin_dal")
    db_mod = types.ModuleType("penguin_dal.db")

    class _StubDB:
        """Minimal DB class supporting ``__new__`` construction offline."""

    db_mod.DB = _StubDB  # type: ignore[attr-defined]
    pkg.db = db_mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "penguin_dal", pkg)
    monkeypatch.setitem(sys.modules, "penguin_dal.db", db_mod)


def test_sqlite_engine_is_engine(sqlite_engine: Engine) -> None:
    assert sqlite_engine is not None
    with sqlite_engine.connect() as conn:
        result = conn.execute(text("SELECT 1"))
        assert result.fetchone() == (1,)


def test_users_posts_engine_has_users_table(users_posts_engine: Engine) -> None:
    with users_posts_engine.connect() as conn:
        rows = conn.execute(text("SELECT email FROM users ORDER BY id")).fetchall()
    emails = [r[0] for r in rows]
    assert "alice@example.com" in emails
    assert "bob@example.com" in emails


def test_users_posts_engine_has_posts_table(users_posts_engine: Engine) -> None:
    with users_posts_engine.connect() as conn:
        count = conn.execute(text("SELECT COUNT(*) FROM posts")).scalar()
    assert count == 3


@pytest.mark.usefixtures("_ensure_penguin_dal")
def test_dal_db_reflects_metadata(dal_db: Any) -> None:
    assert isinstance(dal_db._metadata, MetaData)
    assert "users" in dal_db._metadata.tables
    assert "posts" in dal_db._metadata.tables
