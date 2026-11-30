# penguin-dal Changelog

## 0.4.2 (unreleased)

### New Features

- **First-class transactions**: `with db.transaction() as tx:` / `async with adb.transaction() as tx:`
  pin one connection; commit on clean exit, rollback + re-raise on any exception
- `tx.<table>` (insert/bulk_insert/[pk]), `tx(query)` (select/update/delete/count/exists) and
  `tx.executesql()` all run on the pinned transaction; `db.<table>`/`db(query)` in the same
  thread/task are routed to it too (ContextVar; other threads/tasks stay isolated)
- Nested `db.transaction()` / `tx.transaction()` opens a SAVEPOINT (`begin_nested`): an error rolls
  back to the savepoint only and re-raises; released savepoint work commits/rolls back with the
  outer block
- OTel spans `penguin_dal.transaction` / `penguin_dal.transaction.savepoint` with `db.system` and
  `penguin_dal.tx.outcome` (no SQL or params recorded); optional extra `penguin-dal[otel]`
- `Tx` and new `AsyncTx` exported from `penguin_dal`

### Behaviour Changes

- SQLite engines disable pysqlite/aiosqlite driver-level transaction control and let SQLAlchemy
  emit `BEGIN` (documented SQLAlchemy recipe) so SAVEPOINT works

## 0.2.0 (2026-03-10)

### New Features

- **Read/write splitting**: `DatabaseManager` class manages primary and replica connections with automatic routing
- **Flask read URI**: `init_dal(app, read_uri=...)` and `DATABASE_READ_URL` env var support
- `DatabaseManager.__call__` routes queries to read replica by default
- `DatabaseManager.close()` cleanly closes both primary and replica connections

### Bug Fixes

- None

## 0.1.0

- Initial release
- `DB` and `AsyncDB` with PyDAL-compatible query syntax
- Table reflection — no `define_table()` required
- `TableProxy`, `FieldProxy`, `Query`, `QuerySet`, `AsyncQuerySet`
- `Row` and `Rows` result types with dict and attribute access
- Cursor-based and page-based pagination
- `bulk_insert()` for batch operations
- Validators and `@validated_columns` decorator
- Flask extension (`init_dal`, `get_db`)
- Quart extension (`init_dal`, `get_db`)
- Connection pooling via SQLAlchemy pool
- All backends: PostgreSQL, MySQL, MariaDB Galera, MSSQL, Firebird, SQLite
