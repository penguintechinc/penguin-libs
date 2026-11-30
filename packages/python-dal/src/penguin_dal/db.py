"""DB (sync) and AsyncDB (async) entry points."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Any, cast

from sqlalchemy import MetaData, Table, create_engine, event
from sqlalchemy.orm import sessionmaker

from penguin_dal.backends import ensure_async_uri, get_engine_kwargs, normalize_uri
from penguin_dal.exceptions import TableNotFoundError
from penguin_dal.query import AsyncQuerySet, Query, QuerySet, Rows
from penguin_dal.table_proxy import TableProxy


def _shape_result(
    result: Any,
    as_dict: bool = False,
    as_ordered_dict: bool = False,
    fields: list[Any] | tuple[Any, ...] | None = None,
    colnames: list[str] | tuple[str, ...] | None = None,
    return_rowcount: bool = False,
) -> list[tuple[Any, ...]] | list[dict[str, Any]] | list[Any] | Rows | int | None:
    """Shape a SQLAlchemy CursorResult into penguin_dal's executesql return types.

    Shared by DB.executesql and Tx.executesql so both raw-SQL entry points
    (single-statement autocommit and pinned-connection transaction) apply
    identical row-shaping rules.
    """
    from collections import OrderedDict

    from penguin_dal.query import Row, Rows

    if not result.returns_rows:
        if return_rowcount:
            return result.rowcount if result.rowcount is not None else -1
        return None

    rows = result.fetchall()
    col_names = list(result.keys())
    field_list = fields or colnames

    if as_ordered_dict:
        return [OrderedDict(zip(col_names, row)) for row in rows]
    if as_dict:
        return [dict(zip(col_names, row)) for row in rows]
    if field_list:
        col_names_custom = [getattr(f, "name", None) or str(f) for f in field_list]
        row_objs = [Row(dict(zip(col_names_custom, row))) for row in rows]
        return Rows(row_objs)
    return [tuple(row) for row in rows]


def _enable_sqlite_savepoints(engine: Any) -> None:
    """Make SAVEPOINT work on SQLite (pysqlite and aiosqlite).

    The sqlite3 driver's legacy implicit-transaction handling breaks
    SAVEPOINT/begin_nested. Per the SQLAlchemy SQLite docs, turn driver-level
    transaction control off and let SQLAlchemy emit BEGIN itself. No-op for
    other dialects.
    """
    if engine.dialect.name != "sqlite":
        return

    @event.listens_for(engine, "connect")
    def _no_driver_tx(dbapi_conn: Any, _record: Any) -> None:
        dbapi_conn.isolation_level = None

    @event.listens_for(engine, "begin")
    def _emit_begin(conn: Any) -> None:
        conn.exec_driver_sql("BEGIN")


def _route(db: Any) -> Any:
    """Return the active transaction's pinned session, else the DB session factory.

    Read via ``__dict__`` so DB objects built without ``__init__`` (test
    doubles, subclasses) keep the plain auto-commit behaviour.
    """
    var = db.__dict__.get("_active_tx")
    tx = var.get() if var is not None else None
    return tx._session if tx is not None else db._session_factory


def _tracer() -> Any:
    """Return an OpenTelemetry tracer, or None when opentelemetry-api is absent.

    The API package is an optional extra (``penguin-dal[otel]``); without it
    the transaction runs untraced. With the API but no SDK configured, the
    global no-op tracer is returned, so a dead exporter never breaks a query.
    """
    try:
        from opentelemetry import trace
    except ImportError:  # pragma: no cover - exercised only without the extra
        return None
    return trace.get_tracer("penguin_dal")


@contextmanager
def _tx_span(name: str, dialect: str, nested: bool) -> Iterator[Any]:
    """Wrap a transaction in an OTel span recording outcome and nesting.

    Sets ``db.system``, ``penguin_dal.tx.nested`` and, on exit,
    ``penguin_dal.tx.outcome`` (commit/rollback). No SQL text or bound
    parameters are recorded, so PII never enters span attributes.
    """
    tracer = _tracer()
    if tracer is None:  # pragma: no cover - exercised only without the extra
        yield None
        return
    from opentelemetry import trace

    with tracer.start_as_current_span(
        name,
        attributes={"db.system": dialect, "penguin_dal.tx.nested": nested},
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        try:
            yield span
        except BaseException as exc:
            # Never record str(exc)/traceback: SQLAlchemy errors embed SQL and
            # bound params (PII/secrets). Only the exception class name.
            span.set_attribute("penguin_dal.tx.outcome", "rollback")
            span.set_attribute("error.type", type(exc).__name__)
            span.set_status(trace.Status(trace.StatusCode.ERROR))
            raise
        span.set_attribute("penguin_dal.tx.outcome", "commit")


class _PinnedSession:
    """Session stand-in that routes QuerySet/TableProxy DML onto a pinned connection.

    QuerySet and TableProxy call ``session.execute()`` then ``session.commit()``
    per statement. Inside a transaction the commit must be deferred to the
    enclosing ``transaction()`` block, so ``commit()`` here is a no-op and the
    context manager never closes the shared connection.
    """

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def __call__(self) -> _PinnedSession:
        return self

    def __enter__(self) -> _PinnedSession:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def execute(self, stmt: Any, params: Any = None) -> Any:
        """Execute a SQLAlchemy statement on the pinned connection."""
        return self._conn.execute(stmt, params)

    def commit(self) -> None:
        """Defer commit to the enclosing transaction() block (no-op)."""


class _AsyncPinnedSession:
    """Async twin of _PinnedSession for AsyncQuerySet/TableProxy async DML.

    Routes ``await session.execute()`` to the pinned AsyncConnection and turns
    per-statement ``await session.commit()`` into a no-op so the enclosing
    ``async with db.transaction()`` block owns commit/rollback.
    """

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def __call__(self) -> _AsyncPinnedSession:
        return self

    async def __aenter__(self) -> _AsyncPinnedSession:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def execute(self, stmt: Any, params: Any = None) -> Any:
        """Execute a SQLAlchemy statement on the pinned async connection."""
        return await self._conn.execute(stmt, params)

    async def commit(self) -> None:
        """Defer commit to the enclosing transaction() block (no-op)."""


class Tx:
    """Transaction handle bound to one pinned connection.

    Yielded by ``DB.transaction()``. Exposes the normal DAL surface —
    ``tx.<table>`` (insert/bulk_insert/[pk]), ``tx(query)`` (select/update/
    delete/count/exists) and ``tx.executesql()`` — all running on the same
    connection and transaction. ``tx.transaction()`` opens a SAVEPOINT.
    """

    def __init__(self, conn: Any, db: DB | None = None) -> None:
        self._conn = conn
        self._db = db
        self._session = _PinnedSession(conn)

    @property
    def connection(self) -> Any:
        """The pinned SQLAlchemy Connection this transaction runs on."""
        return self._conn

    def _require_db(self) -> DB:
        """Return the owning DB or fail loudly for a raw (DB-less) Tx."""
        if self._db is None:
            raise TypeError("Tx was created without a DB; only executesql() is available")
        return self._db

    def __getattr__(self, name: str) -> TableProxy:
        if name.startswith("_"):
            raise AttributeError(name)
        db = self._require_db()
        table = db._get_table(name)
        return TableProxy(table, self._session, db._validators.get(name, {}))

    def __call__(self, query: Query) -> QuerySet:
        """Create a QuerySet bound to this transaction's connection."""
        db = self._require_db()
        return QuerySet(db._extract_table(query), query, self._session)

    @contextmanager
    def transaction(self) -> Iterator[Tx]:
        """Open a SAVEPOINT on this connection (see DB.transaction)."""
        with self._require_db()._nested(self) as tx:
            yield tx

    def executesql(
        self,
        query: str,
        placeholders: list[Any] | tuple[Any, ...] | dict[str, Any] | None = None,
        as_dict: bool = False,
        return_rowcount: bool = False,
    ) -> list[tuple[Any, ...]] | list[dict[str, Any]] | int | None:
        """Execute raw SQL on the transaction's pinned connection.

        Same driver-native paramstyle as DB.executesql (? sqlite, %s/%(name)s
        psycopg2). Does not commit — the enclosing DB.transaction() context
        commits on clean exit or rolls back on exception.
        """
        if placeholders is not None:
            result = self._conn.exec_driver_sql(query, placeholders)
        else:
            result = self._conn.exec_driver_sql(query)
        # Tx.executesql never passes fields/colnames/as_ordered_dict, so
        # _shape_result's broader union collapses to this narrower type.
        return cast(
            "list[tuple[Any, ...]] | list[dict[str, Any]] | int | None",
            _shape_result(result, as_dict=as_dict, return_rowcount=return_rowcount),
        )


class AsyncTx:
    """Async transaction handle bound to one pinned AsyncConnection.

    Yielded by ``AsyncDB.transaction()``. ``tx.<table>.insert()`` and
    ``tx(query).select()/update()/delete()`` are awaited as on AsyncDB but
    run on the pinned connection; ``tx.transaction()`` opens a SAVEPOINT.
    """

    def __init__(self, conn: Any, db: AsyncDB) -> None:
        self._conn = conn
        self._db = db
        self._session = _AsyncPinnedSession(conn)

    @property
    def connection(self) -> Any:
        """The pinned SQLAlchemy AsyncConnection this transaction runs on."""
        return self._conn

    def __getattr__(self, name: str) -> TableProxy:
        if name.startswith("_"):
            raise AttributeError(name)
        table = self._db._get_table(name)
        return TableProxy(table, self._session, self._db._validators.get(name, {}), is_async=True)

    def __call__(self, query: Query) -> AsyncQuerySet:
        """Create an AsyncQuerySet bound to this transaction's connection."""
        return AsyncQuerySet(self._db._extract_table(query), query, self._session)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncTx]:
        """Open a SAVEPOINT on this connection (see AsyncDB.transaction)."""
        async with self._db._nested(self) as tx:
            yield tx

    async def executesql(
        self,
        query: str,
        placeholders: list[Any] | tuple[Any, ...] | dict[str, Any] | None = None,
        as_dict: bool = False,
        return_rowcount: bool = False,
    ) -> list[tuple[Any, ...]] | list[dict[str, Any]] | int | None:
        """Execute raw SQL on the pinned async connection without committing."""
        if placeholders is not None:
            result = await self._conn.exec_driver_sql(query, placeholders)
        else:
            result = await self._conn.exec_driver_sql(query)
        return cast(
            "list[tuple[Any, ...]] | list[dict[str, Any]] | int | None",
            _shape_result(result, as_dict=as_dict, return_rowcount=return_rowcount),
        )


class DB:
    """Synchronous database access with PyDAL-style ergonomics.

    Tables are discovered via SQLAlchemy MetaData.reflect().
    Access tables as attributes: db.users, db.auth_user, etc.
    Build queries with: db(db.users.active == True).select()

    Args:
        uri: Database URI (SQLAlchemy or PyDAL-style).
        pool_size: Connection pool size (default 10).
        echo: If True, echo SQL statements (default False).
        reflect: If True, reflect tables on init (default True).
    """

    def __init__(
        self,
        uri: str,
        pool_size: int = 10,
        echo: bool = False,
        reflect: bool = True,
        migrate: bool = False,
    ) -> None:
        self._uri = normalize_uri(uri)
        self._engine = create_engine(
            self._uri,
            echo=echo,
            **get_engine_kwargs(self._uri, pool_size),
        )
        _enable_sqlite_savepoints(self._engine)
        self._session_factory = sessionmaker(bind=self._engine)
        self._active_tx: ContextVar[Tx | None] = ContextVar(
            f"penguin_dal_tx_{id(self)}", default=None
        )
        self._metadata = MetaData()
        self._validators: dict[str, dict[str, list[Any]]] = {}
        self._models: dict[str, Any] = {}
        self._migrate = migrate

        if reflect:
            self._metadata.reflect(bind=self._engine)

    @property
    def engine(self) -> Any:
        """Underlying SQLAlchemy engine."""
        return self._engine

    @property
    def metadata(self) -> MetaData:
        """SQLAlchemy MetaData with reflected tables."""
        return self._metadata

    @property
    def tables(self) -> dict[str, Table]:
        """All reflected tables."""
        return dict(self._metadata.tables)

    def _get_table(self, name: str) -> Table:
        """Get a reflected table by name.

        Args:
            name: Table name.

        Returns:
            SQLAlchemy Table.

        Raises:
            TableNotFoundError: If table does not exist.
        """
        if name not in self._metadata.tables:
            raise TableNotFoundError(name)
        return self._metadata.tables[name]

    def __getattr__(self, name: str) -> TableProxy:
        if name.startswith("_"):
            raise AttributeError(name)
        table = self._get_table(name)
        validators = self._validators.get(name, {})
        factory = _route(self)
        return TableProxy(table, factory, validators)

    def __call__(self, query: Query) -> QuerySet:
        """Create a QuerySet for a query.

        Usage: db(db.users.active == True).select()

        Args:
            query: Query object from FieldProxy comparisons.

        Returns:
            QuerySet for executing select/update/delete.
        """
        table = self._extract_table(query)
        factory = _route(self)
        return QuerySet(table, query, factory)

    def _extract_table(self, query: Query) -> Table:
        """Extract the table from a query's clause.

        Args:
            query: Query object.

        Returns:
            SQLAlchemy Table referenced in the query.
        """
        if query.table is not None:
            return cast(Table, query.table)
        raise ValueError("Cannot determine table from query")

    def commit(self) -> None:
        """Commit is a no-op for sync DB since QuerySet methods auto-commit.

        Provided for API compatibility with PyDAL.
        """
        pass

    def rollback(self) -> None:
        """Rollback is a documented no-op, mirroring commit().

        QuerySet methods (insert/update/delete/select) auto-commit per
        statement, so there is never a pending write for rollback() to
        undo. This method exists for API compatibility with PyDAL's
        common ``try: ... except: db.rollback(); raise`` idiom: without
        it, ``db.rollback()`` fell through to ``__getattr__`` and raised
        ``TableNotFoundError`` (no table named "rollback"), masking
        whatever exception the caller was trying to handle.

        For an atomic multi-statement unit that genuinely rolls back on
        exception, use ``transaction()`` instead — it pins one
        connection and rolls back internally on error.

        Compat note: because this is now a real method, it shadows
        ``__getattr__`` — a table literally named "rollback" is no
        longer reachable as ``db.rollback`` (use ``db.tables["rollback"]``).
        """
        pass

    def close(self) -> None:
        """Dispose of the engine and connection pool."""
        self._engine.dispose()

    def register_validators(self, table_name: str, validators: dict[str, list[Any]]) -> None:
        """Register validators for a table's columns.

        Args:
            table_name: Name of the table.
            validators: Dict of column_name -> list of validator callables.
        """
        self._validators[table_name] = validators

    def register_model(self, model_class: Any) -> None:
        """Register a SQLAlchemy model, picking up validators if decorated.

        Args:
            model_class: SQLAlchemy model class (may have _dal_validators).
        """
        table_name = getattr(model_class, "__tablename__", None)
        if table_name is None:
            raise ValueError(f"Model {model_class} has no __tablename__")
        self._models[table_name] = model_class
        validators = getattr(model_class, "_dal_validators", None)
        if validators:
            self._validators[table_name] = validators

    def define_table(
        self,
        name: str,
        *fields: Any,
        migrate: bool = False,
        **kwargs: Any,
    ) -> TableProxy:
        """Define a table with PyDAL-style Field objects.

        Creates the table in the database using SQLAlchemy if it doesn't exist.
        If migrate=False (default), only creates if missing (like PyDAL's migrate=False).

        Args:
            name: Table name.
            *fields: Field objects (from penguin_dal.field).
            migrate: If False, create table if not exists. If True, would alter (not supported yet).
            **kwargs: Additional SQLAlchemy Table kwargs.

        Returns:
            TableProxy for the defined table.
        """
        # Import Field here to avoid circular imports
        try:
            from penguin_dal.field import Field
        except ImportError:
            raise ImportError("Field class not available; ensure penguin_dal.field is installed")

        # Build SQLAlchemy columns from Field objects
        columns: list[Any] = []
        validators_dict: dict[str, list[Any]] = {}
        has_id_field = False

        for field in fields:
            if not isinstance(field, Field):
                raise TypeError(f"Expected Field object, got {type(field)}")

            # Convert Field to SQLAlchemy Column
            col = field.to_sa_column()
            columns.append(col)

            # Track if an 'id' field was provided
            if field.type_ == "id":
                has_id_field = True

            # Register validators for this field
            if field.requires:
                validators_dict[field.name] = field.requires

        # Auto-add 'id' primary key if not provided
        if not has_id_field:
            from sqlalchemy import Column, Integer

            id_col = Column(
                "id",
                Integer(),
                primary_key=True,
                autoincrement=True,
            )
            columns.insert(0, id_col)

        # Create SQLAlchemy Table
        table = Table(name, self._metadata, *columns, **kwargs)

        # Create the table in the database
        self._metadata.create_all(self._engine, tables=[table])

        # Register validators if any
        if validators_dict:
            self._validators[name] = validators_dict

        # Return a TableProxy for the table
        return TableProxy(table, self._session_factory, validators_dict)

    def executesql(
        self,
        query: str,
        placeholders: list[Any] | tuple[Any, ...] | dict[str, Any] | None = None,
        as_dict: bool = False,
        fields: list[Any] | tuple[Any, ...] | None = None,
        colnames: list[str] | tuple[str, ...] | None = None,
        as_ordered_dict: bool = False,
        return_rowcount: bool = False,
        check_injection: bool = True,
    ) -> list[tuple[Any, ...]] | list[dict[str, Any]] | list[Any] | Rows | int | None:
        """Execute raw SQL using driver-native paramstyle.

        Raw SQL escape hatch for migrations and bulk operations. Supports
        driver-native parameter styles: ? (sqlite), %s (psycopg2/pymysql),
        %(name)s (pyformat). SQLAlchemy :name style is NOT supported.

        Args:
            query: Raw SQL string with driver-native placeholders.
            placeholders: Positional tuple/list or named dict. Passed directly
                to DBAPI without interpretation.
            as_dict: Return list[dict] with column names as keys.
            fields: Column names for penguin_dal Rows (overrides cursor names).
                Accepts plain strings or PyDAL-style Field objects, whose .name
                is used as the column key.
            colnames: Alias for fields (for PyDAL compatibility).
            as_ordered_dict: Return list[OrderedDict].
            return_rowcount: Return cursor.rowcount (int) instead of None
                for writes/DDL. Enables checking rows affected.
            check_injection: Heuristic SQL injection check (warns only, never
                rejects). Disable per-call if you have legitimate static SQL
                with quoted literals. Disable with check_injection=False.

        Returns:
            None: If no result set (INSERT/UPDATE/DELETE/DDL) and
                return_rowcount=False.
            list[tuple]: Default for SELECT (raw cursor rows).
            list[dict]: If as_dict=True.
            list[OrderedDict]: If as_ordered_dict=True.
            Rows: If fields or colnames provided.
            int: If return_rowcount=True (cursor.rowcount; -1 for DDL).

        Raises:
            ValueError: If invalid parameter combinations (as_dict with fields,
                as_dict with as_ordered_dict, etc.).

        Examples:
            SELECT with positional placeholders (SQLite):
                db.executesql("SELECT * FROM users WHERE id = ?", (1,))

            SELECT with named placeholders (psycopg2):
                db.executesql("SELECT * FROM users WHERE id = %(id)s", {"id": 1})

            INSERT with rowcount:
                count = db.executesql(
                    "INSERT INTO t (col) VALUES (?)",
                    ("val",),
                    return_rowcount=True
                )

            Bulk UPDATE with Rows:
                rows = db.executesql(
                    "SELECT id, name FROM users WHERE active = ?",
                    (1,),
                    fields=["id", "name"]
                )
        """
        import warnings

        from penguin_dal.exceptions import DALSecurityWarning

        # Validate parameter combinations
        if as_dict and (fields or colnames):
            raise ValueError("as_dict=True cannot be used together with fields or colnames")
        if as_dict and as_ordered_dict:
            raise ValueError("as_dict=True cannot be used together with as_ordered_dict=True")

        # Check for SQL injection (heuristic, can be disabled)
        if check_injection and not placeholders:
            if self._check_potential_injection(query):
                warnings.warn(
                    "Potential SQL injection: query contains quoted string literals "
                    "in WHERE/VALUES/IN clause but no placeholders provided. "
                    "Pass values via the placeholders parameter, "
                    "or disable with check_injection=False.",
                    DALSecurityWarning,
                    stacklevel=2,
                )

        # Execute query using driver-native paramstyle
        # Use begin() for writes to ensure auto-commit; connect() for reads
        with self._engine.begin() as conn:
            if placeholders is not None:
                result = conn.exec_driver_sql(query, placeholders)
            else:
                result = conn.exec_driver_sql(query)

            return _shape_result(
                result,
                as_dict=as_dict,
                as_ordered_dict=as_ordered_dict,
                fields=fields,
                colnames=colnames,
                return_rowcount=return_rowcount,
            )

    def _check_potential_injection(self, query: str) -> bool:
        """Heuristic check for quoted string literals in sensitive clauses.

        Returns True if the query contains a quoted string (single or double)
        in a WHERE, VALUES, or IN clause. This is a heuristic and will
        false-positive on legitimate static SQL.

        Args:
            query: SQL query string.

        Returns:
            True if a potential injection risk is detected.
        """
        import re

        # Look for quoted strings in WHERE/VALUES/IN clauses
        # Pattern: case-insensitive WHERE/VALUES/IN followed by quoted content
        pattern = r"(?i)\b(WHERE|VALUES|IN)\s+[^;]+'[^']*'"
        return bool(re.search(pattern, query))

    @contextmanager
    def transaction(self) -> Iterator[Tx]:
        """Run a block as one atomic transaction on a single pinned connection.

        Usage::

            with db.transaction() as tx:
                uid = tx.users.insert(name="a")
                tx(tx.users.id == uid).update(name="b")
                db.audit.insert(user_id=uid)  # also bound to tx (same context)

        Commits on clean exit; on any exception rolls back and re-raises
        (never swallowed). While the block is active, ``db.<table>`` and
        ``db(query)`` in the same thread/task are routed to the transaction
        too, so their per-statement auto-commit is deferred to the block.

        Nesting: calling ``db.transaction()`` or ``tx.transaction()`` inside
        an active block opens a SAVEPOINT (``begin_nested``) on the same
        connection and yields the same ``Tx``. An exception inside the nested
        block rolls back to the savepoint only and re-raises; if the outer
        block catches it, outer work still commits. A clean nested exit
        releases the savepoint; its work commits or rolls back with the
        outer transaction.

        Isolation: the active transaction is tracked in a ContextVar, so
        other threads and asyncio tasks get their own connections and never
        see uncommitted work.

        SQLite note: pysqlite's legacy transaction handling breaks SAVEPOINT;
        DB applies SQLAlchemy's documented fix (driver autocommit off, BEGIN
        emitted by SQLAlchemy) for sqlite URIs.
        """
        active = self._active_tx.get()
        if active is not None:
            with self._nested(active) as tx:
                yield tx
            return
        with _tx_span("penguin_dal.transaction", self._engine.dialect.name, False):
            conn = self._engine.connect()
            try:
                trans = conn.begin()
                tx = Tx(conn, self)
                token = self._active_tx.set(tx)
                try:
                    yield tx
                except BaseException:
                    trans.rollback()
                    raise
                finally:
                    self._active_tx.reset(token)
                trans.commit()
            finally:
                conn.close()

    @contextmanager
    def _nested(self, parent: Tx) -> Iterator[Tx]:
        """Open a SAVEPOINT on ``parent``'s connection; roll back to it on error."""
        with _tx_span("penguin_dal.transaction.savepoint", self._engine.dialect.name, True):
            sp = parent.connection.begin_nested()
            try:
                yield parent
            except BaseException:
                sp.rollback()
                raise
            sp.commit()

    def __repr__(self) -> str:
        table_count = len(self._metadata.tables)
        return f"DB(uri='{self._uri}', tables={table_count})"


class AsyncDB:
    """Asynchronous database access with PyDAL-style ergonomics.

    First-class async support using SQLAlchemy async engine.
    Access tables as attributes: db.users, db.auth_user, etc.
    Build queries with: await db(db.users.active == True).select()

    Args:
        uri: Database URI (will be converted to async driver if needed).
        pool_size: Connection pool size (default 10).
        echo: If True, echo SQL statements (default False).

    Migration gotchas (sync DB -> AsyncDB):
        * **Explicit reflect required.** Sync ``DB`` reflects tables in
          ``__init__``. ``AsyncDB`` cannot — ``__init__`` can't run
          coroutines — so you must ``await db.reflect()`` before
          accessing any ``db.<table>`` attribute, or it raises
          ``TableNotFoundError``.
        * **Async method naming.** Most write operations that need a
          coroutine are separately named: ``async_insert()``,
          ``async_bulk_insert()``. Plain ``insert()`` on a table bound
          to ``AsyncDB`` also now works, but returns a coroutine (it
          delegates to ``async_insert()``) rather than the PK directly —
          you still need ``await db.users.insert(...)``. The
          ``async_``-prefixed names are the stable, explicit spelling;
          prefer them for clarity. WARNING: forgetting that ``await`` no
          longer crashes loudly — it silently returns a never-awaited
          coroutine and performs no write.
        * **``db.<table>[pk]`` has two modes.** Outside a running event
          loop it resolves synchronously and returns ``Row | None``
          directly (same as sync ``DB``). From inside a running loop it
          instead returns a coroutine — ``await db.users[42]`` — since a
          blocking ``run_until_complete()`` can't execute inside an
          already-running loop. Check with ``asyncio.get_running_loop()``
          if your code needs to handle both callers.
    """

    def __init__(
        self,
        uri: str,
        pool_size: int = 10,
        echo: bool = False,
        migrate: bool = False,
    ) -> None:
        from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

        self._uri = ensure_async_uri(uri)
        self._engine = create_async_engine(
            self._uri,
            echo=echo,
            **get_engine_kwargs(self._uri, pool_size),
        )
        _enable_sqlite_savepoints(self._engine.sync_engine)
        self._session_factory = async_sessionmaker(
            bind=self._engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
        self._active_tx: ContextVar[AsyncTx | None] = ContextVar(
            f"penguin_dal_atx_{id(self)}", default=None
        )
        self._metadata = MetaData()
        self._validators: dict[str, dict[str, list[Any]]] = {}
        self._models: dict[str, Any] = {}
        self._reflected = False
        self._migrate = migrate

    async def reflect(self) -> None:
        """Reflect database tables (must be called after init for async).

        Unlike sync DB which reflects in __init__, async DB requires
        an explicit await db.reflect() call.
        """
        async with self._engine.begin() as conn:
            await conn.run_sync(self._metadata.reflect)
        self._reflected = True

    @property
    def engine(self) -> Any:
        """Underlying SQLAlchemy async engine."""
        return self._engine

    @property
    def metadata(self) -> MetaData:
        """SQLAlchemy MetaData with reflected tables."""
        return self._metadata

    @property
    def tables(self) -> dict[str, Table]:
        """All reflected tables."""
        return dict(self._metadata.tables)

    def _get_table(self, name: str) -> Table:
        if name not in self._metadata.tables:
            raise TableNotFoundError(name)
        return self._metadata.tables[name]

    def __getattr__(self, name: str) -> TableProxy:
        if name.startswith("_"):
            raise AttributeError(name)
        table = self._get_table(name)
        validators = self._validators.get(name, {})
        factory = _route(self)
        return TableProxy(table, factory, validators, is_async=True)

    def __call__(self, query: Query) -> AsyncQuerySet:
        """Create an AsyncQuerySet for a query.

        Usage: await db(db.users.active == True).select()
        """
        table = self._extract_table(query)
        factory = _route(self)
        return AsyncQuerySet(table, query, factory)

    def _extract_table(self, query: Query) -> Table:
        if query.table is not None:
            return cast(Table, query.table)
        raise ValueError("Cannot determine table from query")

    async def commit(self) -> None:
        """Commit is a no-op since AsyncQuerySet methods auto-commit."""
        pass

    async def rollback(self) -> None:
        """Rollback is a documented no-op, mirroring commit().

        AsyncQuerySet methods (insert/update/delete/select) auto-commit
        per statement, so there is never a pending write for rollback()
        to undo. Provided for API compatibility with PyDAL's ``try: ...
        except: await db.rollback(); raise`` idiom: without it,
        ``db.rollback()`` fell through to ``__getattr__`` and raised
        ``TableNotFoundError`` (no table named "rollback"), masking
        whatever exception the caller was trying to handle.

        AsyncDB has no ``transaction()`` equivalent yet (only sync
        ``DB.transaction()`` pins a connection for an atomic
        multi-statement unit) — this rollback() cannot provide that
        atomicity, it is a no-op like commit().

        Compat note: because this is now a real method, it shadows
        ``__getattr__`` — a table literally named "rollback" is no
        longer reachable as ``db.rollback`` (use ``db.tables["rollback"]``).
        """
        pass

    async def close(self) -> None:
        """Dispose of the async engine."""
        await self._engine.dispose()

    def register_validators(self, table_name: str, validators: dict[str, list[Any]]) -> None:
        """Register validators for a table's columns."""
        self._validators[table_name] = validators

    def register_model(self, model_class: Any) -> None:
        """Register a SQLAlchemy model, picking up validators if decorated."""
        table_name = getattr(model_class, "__tablename__", None)
        if table_name is None:
            raise ValueError(f"Model {model_class} has no __tablename__")
        self._models[table_name] = model_class
        validators = getattr(model_class, "_dal_validators", None)
        if validators:
            self._validators[table_name] = validators

    async def define_table(
        self,
        name: str,
        *fields: Any,
        migrate: bool = False,
        **kwargs: Any,
    ) -> TableProxy:
        """Define a table with PyDAL-style Field objects (async).

        Creates the table in the database using SQLAlchemy if it doesn't exist.
        If migrate=False (default), only creates if missing (like PyDAL's migrate=False).

        Args:
            name: Table name.
            *fields: Field objects (from penguin_dal.field).
            migrate: If False, create table if not exists. If True, would alter (not supported yet).
            **kwargs: Additional SQLAlchemy Table kwargs.

        Returns:
            TableProxy for the defined table.
        """
        # Import Field here to avoid circular imports
        try:
            from penguin_dal.field import Field
        except ImportError:
            raise ImportError("Field class not available; ensure penguin_dal.field is installed")

        # Build SQLAlchemy columns from Field objects
        columns: list[Any] = []
        validators_dict: dict[str, list[Any]] = {}
        has_id_field = False

        for field in fields:
            if not isinstance(field, Field):
                raise TypeError(f"Expected Field object, got {type(field)}")

            # Convert Field to SQLAlchemy Column
            col = field.to_sa_column()
            columns.append(col)

            # Track if an 'id' field was provided
            if field.type_ == "id":
                has_id_field = True

            # Register validators for this field
            if field.requires:
                validators_dict[field.name] = field.requires

        # Auto-add 'id' primary key if not provided
        if not has_id_field:
            from sqlalchemy import Column, Integer

            id_col = Column(
                "id",
                Integer(),
                primary_key=True,
                autoincrement=True,
            )
            columns.insert(0, id_col)

        # Create SQLAlchemy Table
        table = Table(name, self._metadata, *columns, **kwargs)

        # Create the table in the database (async)
        async with self._engine.begin() as conn:
            await conn.run_sync(self._metadata.create_all, tables=[table])

        # Register validators if any
        if validators_dict:
            self._validators[name] = validators_dict

        # Return a TableProxy for the table
        return TableProxy(table, self._session_factory, validators_dict, is_async=True)

    async def executesql(
        self,
        query: str,
        placeholders: list[Any] | tuple[Any, ...] | dict[str, Any] | None = None,
        as_dict: bool = False,
        fields: list[Any] | tuple[Any, ...] | None = None,
        colnames: list[str] | tuple[str, ...] | None = None,
        as_ordered_dict: bool = False,
        return_rowcount: bool = False,
        check_injection: bool = True,
    ) -> list[tuple[Any, ...]] | list[dict[str, Any]] | list[Any] | Rows | int | None:
        """Execute raw SQL using driver-native paramstyle (async).

        Raw SQL escape hatch for migrations and bulk operations. Supports
        driver-native parameter styles: ? (sqlite), %s (psycopg2/pymysql),
        %(name)s (pyformat). SQLAlchemy :name style is NOT supported.

        Args:
            query: Raw SQL string with driver-native placeholders.
            placeholders: Positional tuple/list or named dict. Passed directly
                to DBAPI without interpretation.
            as_dict: Return list[dict] with column names as keys.
            fields: Column names for penguin_dal Rows (overrides cursor names).
                Accepts plain strings or PyDAL-style Field objects, whose .name
                is used as the column key.
            colnames: Alias for fields (for PyDAL compatibility).
            as_ordered_dict: Return list[OrderedDict].
            return_rowcount: Return cursor.rowcount (int) instead of None
                for writes/DDL. Enables checking rows affected.
            check_injection: Heuristic SQL injection check (warns only, never
                rejects). Disable per-call if you have legitimate static SQL
                with quoted literals. Disable with check_injection=False.

        Returns:
            None: If no result set (INSERT/UPDATE/DELETE/DDL) and
                return_rowcount=False.
            list[tuple]: Default for SELECT (raw cursor rows).
            list[dict]: If as_dict=True.
            list[OrderedDict]: If as_ordered_dict=True.
            Rows: If fields or colnames provided.
            int: If return_rowcount=True (cursor.rowcount; -1 for DDL).

        Raises:
            ValueError: If invalid parameter combinations (as_dict with fields,
                as_dict with as_ordered_dict, etc.).

        Examples:
            SELECT with positional placeholders (SQLite):
                await db.executesql("SELECT * FROM users WHERE id = ?", (1,))

            SELECT with named placeholders (psycopg2):
                await db.executesql("SELECT * FROM users WHERE id = %(id)s", {"id": 1})

            INSERT with rowcount:
                count = await db.executesql(
                    "INSERT INTO t (col) VALUES (?)",
                    ("val",),
                    return_rowcount=True
                )
        """
        import warnings
        from collections import OrderedDict

        from penguin_dal.exceptions import DALSecurityWarning
        from penguin_dal.query import Row, Rows

        # Validate parameter combinations
        if as_dict and (fields or colnames):
            raise ValueError("as_dict=True cannot be used together with fields or colnames")
        if as_dict and as_ordered_dict:
            raise ValueError("as_dict=True cannot be used together with as_ordered_dict=True")

        # Check for SQL injection (heuristic, can be disabled)
        if check_injection and not placeholders:
            if self._check_potential_injection(query):
                warnings.warn(
                    "Potential SQL injection: query contains quoted string literals "
                    "in WHERE/VALUES/IN clause but no placeholders provided. "
                    "Pass values via the placeholders parameter, "
                    "or disable with check_injection=False.",
                    DALSecurityWarning,
                    stacklevel=2,
                )

        # Use the provided fields or colnames
        field_list = fields or colnames

        # Execute query using driver-native paramstyle
        # Use begin() for writes to ensure auto-commit; connect() for reads
        async with self._engine.begin() as conn:
            if placeholders is not None:
                result = await conn.exec_driver_sql(query, placeholders)
            else:
                result = await conn.exec_driver_sql(query)

            # No result set (INSERT/UPDATE/DELETE/DDL)
            if not result.returns_rows:
                if return_rowcount:
                    return result.rowcount if result.rowcount is not None else -1
                return None

            # Fetch all rows
            rows = result.fetchall()
            col_names = list(result.keys())

            # Apply return format
            if as_ordered_dict:
                return [OrderedDict(zip(col_names, row)) for row in rows]
            elif as_dict:
                return [dict(zip(col_names, row)) for row in rows]
            elif field_list:
                # Build Rows with custom field names
                # Accept plain column names or PyDAL-style Field objects; Field
                # instances carry the column name on .name, strings are used as-is.
                col_names_custom = [getattr(f, "name", None) or str(f) for f in field_list]
                row_objs = [Row(dict(zip(col_names_custom, row))) for row in rows]
                return Rows(row_objs)
            else:
                # Default: return raw tuples (convert from SQLAlchemy Row)
                return [tuple(row) for row in rows]

    def _check_potential_injection(self, query: str) -> bool:
        """Heuristic check for quoted string literals in sensitive clauses.

        Returns True if the query contains a quoted string (single or double)
        in a WHERE, VALUES, or IN clause. This is a heuristic and will
        false-positive on legitimate static SQL.

        Args:
            query: SQL query string.

        Returns:
            True if a potential injection risk is detected.
        """
        import re

        # Look for quoted strings in WHERE/VALUES/IN clauses
        # Pattern: case-insensitive WHERE/VALUES/IN followed by quoted content
        pattern = r"(?i)\b(WHERE|VALUES|IN)\s+[^;]+'[^']*'"
        return bool(re.search(pattern, query))

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncTx]:
        """Async twin of DB.transaction(): one pinned connection, atomic block.

        ``async with db.transaction() as tx:`` commits on clean exit, rolls
        back and re-raises on any exception, and routes ``tx.<table>``,
        ``tx(query)``, ``db.<table>`` and ``db(query)`` (same task) onto the
        pinned connection. Nested calls open a SAVEPOINT with the same
        semantics as the sync API. Concurrent tasks are isolated via a
        ContextVar — each gets its own connection.
        """
        active = self._active_tx.get()
        if active is not None:
            async with self._nested(active) as tx:
                yield tx
            return
        with _tx_span("penguin_dal.transaction", self._engine.dialect.name, False):
            conn = await self._engine.connect()
            try:
                trans = await conn.begin()
                tx = AsyncTx(conn, self)
                token = self._active_tx.set(tx)
                try:
                    yield tx
                except BaseException:
                    await trans.rollback()
                    raise
                finally:
                    self._active_tx.reset(token)
                await trans.commit()
            finally:
                await conn.close()

    @asynccontextmanager
    async def _nested(self, parent: AsyncTx) -> AsyncIterator[AsyncTx]:
        """Open a SAVEPOINT on ``parent``'s connection; roll back to it on error."""
        with _tx_span("penguin_dal.transaction.savepoint", self._engine.dialect.name, True):
            sp = await parent.connection.begin_nested()
            try:
                yield parent
            except BaseException:
                await sp.rollback()
                raise
            await sp.commit()

    def __repr__(self) -> str:
        table_count = len(self._metadata.tables)
        return f"AsyncDB(uri='{self._uri}', tables={table_count})"


class DatabaseManager:
    """Manages primary (write) and optional replica (read) connections.

    Provides read/write splitting by routing SELECT-style operations to a
    read replica and write operations to the primary database.

    Usage::

        manager = DatabaseManager(
            write_url="postgresql://primary/db",
            read_url="postgresql://replica/db",
        )
        # Routes to replica
        rows = manager.read.select(manager.read.users.id > 0)
        # Routes to primary
        manager.write.insert(manager.write.users, name="Alice")
    """

    def __init__(
        self,
        write_url: str,
        read_url: str | None = None,
        **kwargs: Any,
    ) -> None:
        self.write: DB = DB(write_url, **kwargs)
        self.read: DB = DB(read_url, **kwargs) if read_url else self.write

    def __call__(self, query: Query) -> QuerySet:
        """Route top-level queries through the read connection by default."""
        return self.read(query)

    def close(self) -> None:
        """Close both connections (safely handles shared read==write case)."""
        self.write.close()
        if self.read is not self.write:
            self.read.close()

    def __repr__(self) -> str:
        has_replica = self.read is not self.write
        return f"DatabaseManager(write={self.write!r}, has_replica={has_replica})"
