"""Tests for the first-class DB/AsyncDB transaction API (real SQLite)."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
import pytest_asyncio
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from penguin_dal import DB, AsyncDB, AsyncTx, Tx
from penguin_dal.exceptions import TableNotFoundError

_EXPORTER = InMemorySpanExporter()
_provider = TracerProvider()
_provider.add_span_processor(SimpleSpanProcessor(_EXPORTER))
trace.set_tracer_provider(_provider)

DDL = "CREATE TABLE widget (id INTEGER PRIMARY KEY, name TEXT)"


class BoomError(RuntimeError):
    """Sentinel exception raised inside transaction blocks."""


@pytest.fixture
def db(tmp_path: Path) -> Iterator[DB]:
    """File-backed sync DB with a reflected ``widget`` table."""
    uri = f"sqlite:///{tmp_path / 't.db'}"
    DB(uri, reflect=False).executesql(DDL)
    d = DB(uri)
    _EXPORTER.clear()
    yield d
    d.close()


@pytest_asyncio.fixture
async def adb(tmp_path: Path) -> AsyncIterator[AsyncDB]:
    """File-backed AsyncDB (aiosqlite) with a reflected ``widget`` table."""
    uri = f"sqlite:///{tmp_path / 'a.db'}"
    DB(uri, reflect=False).executesql(DDL)
    d = AsyncDB(uri)
    await d.reflect()
    yield d
    await d.close()


def names(db: DB) -> list[str]:
    """Committed widget names, read on a fresh connection."""
    return sorted(r.name for r in db(db.widget.id > 0).select())


# ---------------------------------------------------------------- sync


def test_commit_via_dal_api(db: DB) -> None:
    with db.transaction() as tx:
        assert isinstance(tx, Tx)
        pk = tx.widget.insert(name="a")
        tx.widget.bulk_insert([{"name": "b"}, {"name": "c"}])
        assert tx(tx.widget.id == pk).update(name="a2") == 1
        assert tx(tx.widget.name == "c").delete() == 1
        assert tx(tx.widget.id > 0).count() == 2
        assert tx(tx.widget.name == "b").exists()
        assert tx.widget[pk].name == "a2"
    assert names(db) == ["a2", "b"]


def test_rollback_on_exception_reraises(db: DB) -> None:
    with pytest.raises(BoomError):
        with db.transaction() as tx:
            tx.widget.insert(name="a")
            tx.executesql("INSERT INTO widget (name) VALUES (?)", ("b",))
            raise BoomError
    assert names(db) == []


def test_db_ops_inside_block_bind_to_tx(db: DB) -> None:
    with pytest.raises(BoomError):
        with db.transaction():
            db.widget.insert(name="a")
            assert db(db.widget.id > 0).count() == 1
            raise BoomError
    assert names(db) == []


def test_nested_savepoint_rollback_keeps_outer(db: DB) -> None:
    with db.transaction() as tx:
        tx.widget.insert(name="outer")
        with pytest.raises(BoomError):
            with tx.transaction() as inner:
                assert inner is tx
                tx.widget.insert(name="inner")
                raise BoomError
        with db.transaction():  # db-level nesting is also a savepoint
            db.widget.insert(name="kept")
    assert names(db) == ["kept", "outer"]


def test_nested_commit_rolled_back_by_outer(db: DB) -> None:
    with pytest.raises(BoomError):
        with db.transaction() as tx:
            with tx.transaction():
                tx.widget.insert(name="inner")
            raise BoomError
    assert names(db) == []


def test_concurrent_threads_isolated(db: DB) -> None:
    inserted = threading.Event()
    release = threading.Event()
    seen: list[int] = []
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            with db.transaction() as tx:
                tx.widget.insert(name="t")
                inserted.set()
                release.wait(5)
        except BaseException as exc:  # surfaced via assertion below
            errors.append(exc)

    t = threading.Thread(target=writer)
    t.start()
    assert inserted.wait(5)
    seen.append(db(db.widget.id > 0).count())  # not bound to the writer's tx
    release.set()
    t.join(5)
    assert errors == []
    assert seen == [0]
    assert names(db) == ["t"]


def test_otel_spans_record_outcome(db: DB) -> None:
    with db.transaction() as tx:
        with tx.transaction():
            tx.widget.insert(name="a")
    with pytest.raises(BoomError):
        with db.transaction():
            raise BoomError
    spans = {
        (s.name, s.attributes["penguin_dal.tx.outcome"]) for s in _EXPORTER.get_finished_spans()
    }
    assert ("penguin_dal.transaction.savepoint", "commit") in spans
    assert ("penguin_dal.transaction", "commit") in spans
    assert ("penguin_dal.transaction", "rollback") in spans
    for s in _EXPORTER.get_finished_spans():
        assert s.attributes["db.system"] == "sqlite"


def test_tx_unknown_and_private_attrs(db: DB) -> None:
    with db.transaction() as tx:
        with pytest.raises(TableNotFoundError):
            _ = tx.nope
        with pytest.raises(AttributeError):
            _ = tx._missing
        assert tx.connection is not None


def test_raw_tx_without_db_fails_loudly(db: DB) -> None:
    with db.engine.connect() as conn:
        raw = Tx(conn)
        with pytest.raises(TypeError):
            _ = raw.widget
        with pytest.raises(TypeError):
            raw(db.widget.id == 1)
        with pytest.raises(TypeError):
            with raw.transaction():
                pass


# --------------------------------------------------------------- async


async def anames(db: AsyncDB) -> list[str]:
    """Committed widget names via the async API."""
    return sorted(r.name for r in await db(db.widget.id > 0).select())


@pytest.mark.asyncio
async def test_async_commit(adb: AsyncDB) -> None:
    async with adb.transaction() as tx:
        assert isinstance(tx, AsyncTx)
        pk = await tx.widget.insert(name="a")
        await tx.widget.async_bulk_insert([{"name": "b"}, {"name": "c"}])
        assert await tx(tx.widget.id == pk).update(name="a2") == 1
        assert await tx(tx.widget.name == "c").delete() == 1
        assert await tx(tx.widget.id > 0).count() == 2
        assert await tx(tx.widget.name == "b").exists()
        assert await tx.executesql("SELECT count(*) FROM widget") == [(2,)]
        assert tx.connection is not None
        with pytest.raises(AttributeError):
            _ = tx._missing
    assert await anames(adb) == ["a2", "b"]


@pytest.mark.asyncio
async def test_async_rollback_and_db_binding(adb: AsyncDB) -> None:
    with pytest.raises(BoomError):
        async with adb.transaction() as tx:
            await tx.widget.insert(name="a")
            await adb.widget.insert(name="b")
            await tx.executesql("INSERT INTO widget (name) VALUES (?)", ("c",))
            raise BoomError
    assert await anames(adb) == []


@pytest.mark.asyncio
async def test_async_nested_savepoint(adb: AsyncDB) -> None:
    async with adb.transaction() as tx:
        await tx.widget.insert(name="outer")
        with pytest.raises(BoomError):
            async with tx.transaction():
                await tx.widget.insert(name="inner")
                raise BoomError
        async with adb.transaction():
            await adb.widget.insert(name="kept")
    assert await anames(adb) == ["kept", "outer"]


@pytest.mark.asyncio
async def test_async_concurrent_tasks_isolated(adb: AsyncDB) -> None:
    inserted = asyncio.Event()
    release = asyncio.Event()

    async def writer() -> None:
        async with adb.transaction() as tx:
            await tx.widget.insert(name="t")
            inserted.set()
            await release.wait()

    task = asyncio.create_task(writer())
    await asyncio.wait_for(inserted.wait(), 5)
    seen = await adb(adb.widget.id > 0).count()  # other task: own connection
    release.set()
    await asyncio.wait_for(task, 5)
    assert seen == 0
    assert await anames(adb) == ["t"]


def test_savepoint_fix_skips_non_sqlite() -> None:
    from types import SimpleNamespace

    from penguin_dal.db import _enable_sqlite_savepoints

    engine = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    _enable_sqlite_savepoints(engine)  # no listeners registered, no error


def test_failed_tx_span_leaks_no_sql_or_params(db: DB) -> None:
    """Regression (security MEDIUM): exception text with bound params must not reach OTel."""
    from sqlalchemy.exc import SQLAlchemyError

    secret = "s3cr3t-ssn-123-45-6789"
    _EXPORTER.clear()
    with pytest.raises(SQLAlchemyError):
        with db.transaction() as tx:
            tx.executesql("INSERT INTO no_such_table (x) VALUES (?)", (secret,))
    spans = [s for s in _EXPORTER.get_finished_spans() if s.name == "penguin_dal.transaction"]
    assert len(spans) == 1
    span = spans[0]
    assert span.events == () or len(span.events) == 0
    assert span.status.status_code.name == "ERROR"
    assert not span.status.description
    assert span.attributes["error.type"] == "OperationalError"
    blob = repr(dict(span.attributes)) + repr(span.status)
    assert secret not in blob
    assert "no_such_table" not in blob
