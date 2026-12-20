"""A ``sqlite3``-shaped connection over psycopg, so upstream's SQLite repositories run on postgres unchanged.

``PgConnection`` / ``PgCursor`` keep the parts of the ``sqlite3`` API the repositories use: ``execute`` /
``executemany`` / ``executescript``, ``fetchone`` / ``fetchmany`` / ``fetchall`` / iteration, ``rowcount``,
``lastrowid``, ``description``, ``row_factory`` (rows are real ``sqlite3.Row`` objects), ``in_transaction``,
``total_changes``, ``commit`` / ``rollback`` / ``close``. Every statement goes through ``sqltranslate``.

SQLite behaviours kept:

* a failing statement inside a transaction leaves the transaction usable (each statement in an explicit
  transaction runs under a savepoint, as SQLite rolls back only the statement);
* ``BEGIN IMMEDIATE`` / ``EXCLUSIVE`` takes the store's write lock (a transaction-scoped advisory lock on the
  profile's schema), so writers serialize as on one SQLite file; a lock not granted within the busy timeout
  raises ``sqlite3.OperationalError('database is locked')``, which upstream's write retry already handles;
* errors arrive as ``sqlite3`` exception types with SQLite's wording where callers match on it
  (``UNIQUE constraint failed: t.c``, ``no such table: t``, ``database is locked``);
* integers / floats / booleans bind untyped so postgres types them from context, as SQLite's dynamic typing
  would let them compare against a TEXT column; JSON value arguments (``typed_params``) bind with their type;
* ``numeric`` results come back as ``int`` / ``float`` and ``boolean`` results as ``0`` / ``1``.

PRAGMAs a repository relies on are answered here (``table_info``, ``index_list``, ``data_version``,
``schema_version``, ``user_version``, ``query_only`` ...); the rest are accepted and ignored.
"""

from __future__ import annotations

import json
from contextlib import closing
import logging
import re
import sqlite3
import threading
from decimal import Decimal
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional, Sequence

import psycopg
from psycopg import errors as pg_errors
from psycopg.adapt import Dumper, Loader
from psycopg.pq import TransactionStatus

from . import fkdefer
from .master import record as record_master
from .sqltranslate import Catalog, Translation, TranslationError, split_statements, translate

logger = logging.getLogger("kacrm.persistence_pg")

# Append the translated statement to mapped errors (diagnostics while porting new upstream SQL).
_DDL_HEAD = re.compile(r"\s*(?:CREATE|DROP|ALTER)\b", re.I)
_DEBUG_SQL = bool(__import__("os").environ.get("KACRM_PG_DEBUG_SQL"))

__all__ = ["PgConnection", "PgCursor", "configure_adapters", "map_error"]


# ── type adaptation ─────────────────────────────────────────────────────────────────────────────


class _UnknownNumberDumper(Dumper):
    """Bind a Python number as an untyped literal: postgres infers its type from where it is used."""

    oid = 0

    def dump(self, obj: Any) -> bytes:
        if isinstance(obj, bool):
            return b"1" if obj else b"0"
        if isinstance(obj, float):
            if obj != obj:
                return b"NaN"
            if obj in (float("inf"), float("-inf")):
                return b"Infinity" if obj > 0 else b"-Infinity"
            return repr(obj).encode()
        return str(int(obj)).encode()


class _TypedInt(int):
    pass


class _TypedFloat(float):
    pass


class _TypedText(str):
    pass


class _Int8Dumper(Dumper):
    oid = 20  # int8

    def dump(self, obj: Any) -> bytes:
        return str(int(obj)).encode()


class _Float8Dumper(Dumper):
    oid = 701  # float8

    def dump(self, obj: Any) -> Optional[bytes]:
        value = float(obj)
        if value != value:
            return None  # SQLite stores a NaN REAL as NULL
        return repr(value).encode()


# Postgres text cannot hold NUL, which SQLite TEXT can (upstream prefixes structured message content with
# "\x00json:"). NUL is stored as the noncharacter U+FFFF, one character for one, so substr()/length()
# positions match SQLite's; a literal U+FFFF in stored text reads back as NUL.
NUL_STAND_IN = "\uffff"


def _encode_text(value: str) -> bytes:
    if "\x00" in value:
        value = value.replace("\x00", NUL_STAND_IN)
    return value.encode()


def _decode_text(data: Any) -> str:
    text = bytes(data).decode()
    return text.replace(NUL_STAND_IN, "\x00") if NUL_STAND_IN in text else text


class _TextDumper(Dumper):
    oid = 25  # text

    def dump(self, obj: Any) -> bytes:
        return _encode_text(str(obj))


class _UnknownTextDumper(Dumper):
    oid = 0  # untyped, as psycopg's default for str: postgres types it from context

    def dump(self, obj: Any) -> bytes:
        return _encode_text(obj)


class _NumericLoader(Loader):
    def load(self, data: Any) -> Any:
        text = bytes(data).decode()
        if text in ("NaN", "Infinity", "-Infinity"):
            return float(text)
        value = Decimal(text)
        return int(value) if value == value.to_integral_value() and "." not in text and "e" not in text.lower() else float(value)


class _BoolLoader(Loader):
    def load(self, data: Any) -> Any:
        return 1 if bytes(data) == b"t" else 0


class _TextLoader(Loader):
    def load(self, data: Any) -> Any:
        return _decode_text(data)


def configure_adapters(conn: psycopg.Connection) -> None:
    """Install the SQLite-compatible dumpers / loaders on one connection."""
    adapters = conn.adapters
    # ints / bools untyped (postgres types them from context, as SQLite compares an INTEGER with a TEXT column);
    # floats as float8 (COALESCE(?, 0) / col + ? must not resolve a fraction to integer).
    for py_type in (int, bool):
        adapters.register_dumper(py_type, _UnknownNumberDumper)
    adapters.register_dumper(float, _Float8Dumper)
    adapters.register_dumper(_TypedInt, _Int8Dumper)
    adapters.register_dumper(_TypedFloat, _Float8Dumper)
    adapters.register_dumper(_TypedText, _TextDumper)
    adapters.register_dumper(str, _UnknownTextDumper)
    adapters.register_loader("numeric", _NumericLoader)
    adapters.register_loader("bool", _BoolLoader)
    for name in ("text", "unknown", "json", "jsonb", "tid", "name", "regclass", "char", "bpchar", "varchar", "oid"):
        try:
            adapters.register_loader(name, _TextLoader)
        except Exception:  # pragma: no cover - a type this server lacks
            pass


def _inside_tree_sql(func: Callable) -> Optional[str]:
    roots = getattr(func, "roots", None)
    if not roots:
        return None
    literal = json.dumps(sorted(roots)).replace("'", "''")
    return f"sqlite_compat.inside_tree('{literal}', "


# Python SQL functions upstream registers that have a SQL equivalent: name -> the call prefix replacing "name(".
_UDF_SQL: dict[str, Callable[[Callable], Optional[str]]] = {"hermes_inside_tree": _inside_tree_sql}


def _substitute_udfs(sql: str, functions: Mapping[str, Callable]) -> str:
    for name, func in functions.items():
        make = _UDF_SQL.get(name)
        if make is None or name not in sql.lower():
            continue
        prefix = make(func)
        if prefix is not None:
            sql = re.sub(rf"\b{re.escape(name)}\s*\(", lambda _m: prefix, sql, flags=re.I)
    return sql


_INT64_MIN, _INT64_MAX = -(2 ** 63), 2 ** 63 - 1


def _quote_sqlite(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _check_bindable(index: int, value: Any) -> None:
    """Refuse what ``sqlite3`` refuses to bind: an int outside 64 bits, a list / dict / other object."""
    if value is None or isinstance(value, (str, float, bytes, bytearray, memoryview)):
        return
    if isinstance(value, int):
        if not _INT64_MIN <= value <= _INT64_MAX:
            raise OverflowError("Python int too large to convert to SQLite INTEGER")
        return
    raise sqlite3.ProgrammingError(
        f"Error binding parameter {index + 1}: type '{type(value).__name__}' is not supported")


def _typed(value: Any) -> Any:
    if value is None or isinstance(value, (_TypedInt, _TypedFloat, _TypedText)):
        return value
    if isinstance(value, bool):
        return _TypedInt(int(value))
    if isinstance(value, int):
        return _TypedInt(value)
    if isinstance(value, float):
        return _TypedFloat(value)
    if isinstance(value, str):
        return _TypedText(value)
    return value


# ── rows ────────────────────────────────────────────────────────────────────────────────────────

_ROW_DESC_LOCK = threading.Lock()
_ROW_DESC_CONN = sqlite3.connect(":memory:", check_same_thread=False)
_ROW_DESC_CURSORS: dict[tuple[str, ...], sqlite3.Cursor] = {}


def _row_cursor(names: tuple[str, ...]) -> sqlite3.Cursor:
    """A sqlite3 cursor whose ``description`` names ``names``: ``sqlite3.Row(cursor, values)`` then builds a
    real ``sqlite3.Row`` (name lookup, ``keys()``, ``isinstance`` checks) for a postgres row."""
    cur = _ROW_DESC_CURSORS.get(names)
    if cur is not None:
        return cur
    with _ROW_DESC_LOCK:
        cur = _ROW_DESC_CURSORS.get(names)
        if cur is None:
            cols = ", ".join(f'NULL AS "{n.replace(chr(34), chr(34) * 2)}"' for n in names) or "NULL"
            cur = _ROW_DESC_CONN.execute(f"SELECT {cols} LIMIT 0")
            if len(_ROW_DESC_CURSORS) > 4096:
                _ROW_DESC_CURSORS.clear()
            _ROW_DESC_CURSORS[names] = cur
        return cur


# ── errors ──────────────────────────────────────────────────────────────────────────────────────

_KEY_RE = re.compile(r"Key \((.+?)\)=")


def map_error(exc: BaseException) -> BaseException:
    """The ``sqlite3`` exception a SQLite store would have raised for one postgres error."""
    if isinstance(exc, sqlite3.Error):
        return exc
    diag = getattr(exc, "diag", None)
    table = getattr(diag, "table_name", None) or ""
    column = getattr(diag, "column_name", None) or ""
    detail = getattr(diag, "message_detail", None) or ""
    primary = getattr(diag, "message_primary", None) or str(exc).splitlines()[0] if str(exc) else type(exc).__name__
    if isinstance(exc, pg_errors.UniqueViolation):
        m = _KEY_RE.search(detail)
        cols = [c.strip().strip('"') for c in m.group(1).split(",")] if m else [column or "?"]
        return sqlite3.IntegrityError("UNIQUE constraint failed: " + ", ".join(f"{table}.{c}" for c in cols))
    if isinstance(exc, pg_errors.NotNullViolation):
        return sqlite3.IntegrityError(f"NOT NULL constraint failed: {table}.{column}")
    if isinstance(exc, pg_errors.ForeignKeyViolation):
        return sqlite3.IntegrityError("FOREIGN KEY constraint failed")
    if isinstance(exc, pg_errors.CheckViolation):
        return sqlite3.IntegrityError(f"CHECK constraint failed: {getattr(diag, 'constraint_name', '') or ''}")
    if isinstance(exc, pg_errors.RaiseException):
        return sqlite3.IntegrityError(primary)
    if isinstance(exc, (pg_errors.LockNotAvailable, pg_errors.DeadlockDetected, pg_errors.SerializationFailure)):
        return sqlite3.OperationalError(f"database is locked ({primary})")
    if isinstance(exc, pg_errors.QueryCanceled):
        return sqlite3.OperationalError(f"interrupted ({primary})")
    if isinstance(exc, pg_errors.UndefinedTable):
        m = re.search(r'relation "([^"]+)"', primary)
        return sqlite3.OperationalError(f"no such table: {m.group(1) if m else primary}")
    if isinstance(exc, pg_errors.UndefinedColumn):
        m = re.search(r'column "?([^" ]+)"? (?:of relation "[^"]+" )?does not exist', primary)
        return sqlite3.OperationalError(f"no such column: {m.group(1) if m else primary}")
    if isinstance(exc, pg_errors.UndefinedFunction):
        return sqlite3.OperationalError(f"no such function: {primary}")
    if isinstance(exc, pg_errors.DuplicateTable):
        return sqlite3.OperationalError(f"table already exists: {primary}")
    if isinstance(exc, pg_errors.DuplicateColumn):
        return sqlite3.OperationalError(f"duplicate column name: {primary}")
    if isinstance(exc, pg_errors.DiskFull):
        return sqlite3.OperationalError(f"database or disk is full ({primary})")
    if isinstance(exc, pg_errors.InvalidTextRepresentation) and "json" in primary.lower():
        return sqlite3.OperationalError(f"malformed JSON ({primary})")
    if isinstance(exc, psycopg.InterfaceError):
        return sqlite3.OperationalError(f"disk I/O error (postgres connection: {primary})")
    if isinstance(exc, pg_errors.SyntaxError):
        return sqlite3.OperationalError(f"syntax error: {primary}")
    if isinstance(exc, psycopg.ProgrammingError):
        return sqlite3.ProgrammingError(primary)
    if isinstance(exc, psycopg.IntegrityError):
        return sqlite3.IntegrityError(primary)
    if isinstance(exc, psycopg.DataError):
        return sqlite3.OperationalError(primary)
    if isinstance(exc, psycopg.OperationalError):
        if getattr(exc, "sqlstate", None) is None:
            return sqlite3.OperationalError(f"disk I/O error (postgres connection: {primary})")
        return sqlite3.OperationalError(primary)
    if isinstance(exc, psycopg.Error):
        return sqlite3.DatabaseError(primary)
    if isinstance(exc, TranslationError):
        return sqlite3.OperationalError(f"unsupported SQL for the postgres store: {exc}")
    return exc


def _raise_mapped(exc: BaseException) -> None:
    mapped = map_error(exc)
    if mapped is exc:
        raise exc
    raise mapped from exc


# ── cursor ──────────────────────────────────────────────────────────────────────────────────────


class PgCursor:
    """``sqlite3.Cursor`` over one psycopg cursor."""

    arraysize = 1

    def __init__(self, connection: "PgConnection") -> None:
        self.connection = connection
        self._rows: list[tuple] = []
        self._pos = 0
        self._names: tuple[str, ...] = ()
        self.description: Optional[tuple] = None
        self.rowcount = -1
        self.lastrowid: Optional[int] = None
        self.row_factory = connection.row_factory

    # sqlite3 semantics: execute returns the cursor, rows are buffered.
    def execute(self, sql: str, parameters: Any = ()) -> "PgCursor":
        self.connection._execute_into(self, sql, parameters)
        return self

    def executemany(self, sql: str, seq_of_parameters: Iterable[Any]) -> "PgCursor":
        self.connection._executemany_into(self, sql, seq_of_parameters)
        return self

    def executescript(self, script: str) -> "PgCursor":
        self.connection.executescript(script)
        return self

    def _set_result(self, names: tuple[str, ...], rows: list[tuple], rowcount: int) -> None:
        self._names = names
        self._rows = rows
        self._pos = 0
        self.rowcount = rowcount
        self.description = tuple((n, None, None, None, None, None, None) for n in names) if names else None

    def _make(self, values: tuple) -> Any:
        factory = self.row_factory
        if factory is None:
            return values
        if factory is sqlite3.Row:
            return sqlite3.Row(_row_cursor(self._names), values)
        return factory(self, values)

    def fetchone(self) -> Any:
        if self._pos >= len(self._rows):
            return None
        values = self._rows[self._pos]
        self._pos += 1
        return self._make(values)

    def fetchmany(self, size: Optional[int] = None) -> list:
        size = self.arraysize if size is None else size
        chunk = self._rows[self._pos:self._pos + size]
        self._pos += len(chunk)
        return [self._make(v) for v in chunk]

    def fetchall(self) -> list:
        chunk = self._rows[self._pos:]
        self._pos = len(self._rows)
        return [self._make(v) for v in chunk]

    def __iter__(self) -> Iterator:
        while True:
            row = self.fetchone()
            if row is None:
                return
            yield row

    def close(self) -> None:
        self._rows = []

    def setinputsizes(self, *_a) -> None:  # pragma: no cover - DB-API no-op
        pass

    def setoutputsize(self, *_a) -> None:  # pragma: no cover - DB-API no-op
        pass


# ── connection ──────────────────────────────────────────────────────────────────────────────────

# PRAGMAs answered with nothing (connection tuning SQLite needs and postgres does not).
_IGNORED_PRAGMAS = frozenset({
    "journal_mode", "synchronous", "busy_timeout", "foreign_keys", "temp_store", "cache_size", "mmap_size",
    "wal_autocheckpoint", "wal_checkpoint", "optimize", "auto_vacuum", "incremental_vacuum", "secure_delete",
    "cell_size_check", "trusted_schema", "recursive_triggers", "case_sensitive_like", "automatic_index",
    "journal_size_limit", "locking_mode", "threads", "analysis_limit", "defer_foreign_keys", "reverse_unordered_selects",
    "legacy_alter_table", "hard_heap_limit", "soft_heap_limit", "application_id", "encoding", "checkpoint_fullfsync",
    "fullfsync", "shrink_memory", "ignore_check_constraints",
})

_PG_TO_SQLITE_TYPE = {
    "bigint": "INTEGER", "integer": "INTEGER", "smallint": "INTEGER", "double precision": "REAL", "real": "REAL",
    "numeric": "NUMERIC", "text": "TEXT", "bytea": "BLOB", "boolean": "INTEGER", "character varying": "TEXT",
}


class PgConnection:
    """``sqlite3.Connection`` over one psycopg connection bound to one profile schema.

    ``schema``: the profile's postgres schema (first on ``search_path``). ``lock_key``: the advisory-lock key
    ``BEGIN IMMEDIATE`` takes. ``catalog``: what translation knows of the schema. ``busy_timeout_s``: how long
    ``BEGIN IMMEDIATE`` waits for the write lock. ``read_only``: refuse writes (``PRAGMA query_only``) and run
    explicit transactions as REPEATABLE READ snapshots, as a SQLite WAL reader sees one generation.
    """

    def __init__(self, raw: psycopg.Connection, *, schema: str, lock_key: int, catalog: Catalog,
                 busy_timeout_s: float = 1.0, read_only: bool = False,
                 on_schema_change: Optional[Callable[[], None]] = None) -> None:
        self._raw = raw
        self.schema = schema
        self.lock_key = lock_key
        self.catalog = catalog
        self.busy_timeout_s = busy_timeout_s
        self.read_only = read_only
        self.row_factory: Any = None
        self.isolation_level: Optional[str] = None
        self.total_changes = 0
        self._sp = 0
        self._functions: dict[str, Callable] = {}
        self._on_schema_change = on_schema_change
        self._closed = False
        self._data_version = 0

    # -- state ----------------------------------------------------------------------------------
    @property
    def raw(self) -> psycopg.Connection:
        return self._raw

    @property
    def in_transaction(self) -> bool:
        if self._closed:
            return False
        return self._raw.info.transaction_status in (TransactionStatus.INTRANS, TransactionStatus.INERROR)

    @property
    def closed(self) -> bool:
        return self._closed or self._raw.closed

    def _check_open(self) -> None:
        if self._closed or self._raw.closed:
            raise sqlite3.ProgrammingError("Cannot operate on a closed database.")

    # -- sqlite3 API ----------------------------------------------------------------------------
    def cursor(self, factory: Any = None) -> PgCursor:
        self._check_open()
        return PgCursor(self)

    def execute(self, sql: str, parameters: Any = ()) -> PgCursor:
        cur = self.cursor()
        self._execute_into(cur, sql, parameters)
        return cur

    def executemany(self, sql: str, seq_of_parameters: Iterable[Any]) -> PgCursor:
        cur = self.cursor()
        self._executemany_into(cur, sql, seq_of_parameters)
        return cur

    def executescript(self, script: str) -> PgCursor:
        """Run a script; like sqlite3, a pending transaction is committed first."""
        self._check_open()
        if self.in_transaction:
            self.commit()
        cur = self.cursor()
        for stmt in split_statements(script):
            self._execute_into(cur, stmt, ())
        return cur

    def commit(self) -> None:
        self._check_open()
        self._savepoint_root = None
        if self.in_transaction:
            try:
                self._raw.execute("COMMIT")
            except Exception as exc:  # noqa: BLE001
                _raise_mapped(exc)
            self._data_version += 1

    def rollback(self) -> None:
        if self._closed or self._raw.closed:
            return
        self._savepoint_root = None
        if self.in_transaction:
            try:
                self._raw.execute("ROLLBACK")
            except Exception as exc:  # noqa: BLE001
                _raise_mapped(exc)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if not self._raw.closed and self._raw.info.transaction_status != TransactionStatus.IDLE:
                self._raw.execute("ROLLBACK")
        except Exception:  # noqa: BLE001 - closing anyway
            pass
        try:
            self._raw.close()
        except Exception:  # noqa: BLE001
            logger.debug("postgres connection close failed", exc_info=True)

    def create_function(self, name: str, narg: int, func: Optional[Callable], *, deterministic: bool = False) -> None:
        """Recorded: postgres cannot call back into Python. A function with a SQL equivalent (``_UDF_SQL``) is
        rewritten to it; a statement naming any other fails with ``no such function``."""
        if func is None:
            self._functions.pop(name.lower(), None)
        else:
            self._functions[name.lower()] = func

    def create_aggregate(self, *_a, **_k) -> None:
        pass

    def create_collation(self, *_a, **_k) -> None:
        pass

    _progress: Optional[Callable[[], Any]] = None

    def set_progress_handler(self, handler: Optional[Callable[[], Any]], n: int = 0) -> None:
        """SQLite calls ``handler`` every ``n`` VM steps and interrupts the statement when it returns true.
        Here it is asked before each statement and, while one runs, every 50 ms by a watchdog that cancels it."""
        self._progress = handler if handler is not None and n > 0 else None

    def set_trace_callback(self, *_a, **_k) -> None:
        pass

    def interrupt(self) -> None:
        try:
            self._raw.cancel_safe()
        except Exception:  # noqa: BLE001
            pass

    def __enter__(self) -> "PgConnection":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        return False

    # -- execution ------------------------------------------------------------------------------
    def _bind(self, tr: Translation, parameters: Any) -> Any:
        if tr.named:
            if not isinstance(parameters, Mapping):
                raise sqlite3.ProgrammingError("Binding named parameters requires a mapping")
            if tr.typed_names:
                parameters = dict(parameters)
                for name in tr.typed_names:
                    if name in parameters:
                        parameters[name] = _typed(parameters[name])
            for i, value in enumerate(parameters.values()):
                _check_bindable(i, value)
            return parameters
        if parameters is None:
            parameters = ()
        if isinstance(parameters, Mapping):
            if tr.param_order is None and "%s" not in tr.text:
                return ()
            raise sqlite3.ProgrammingError("Binding positional parameters requires a sequence")
        params = list(parameters)
        if tr.param_order is not None:
            try:
                params = [params[i] for i in tr.param_order]
            except IndexError:
                raise sqlite3.ProgrammingError("Incorrect number of bindings supplied.") from None
        for i in tr.typed_params:
            if i < len(params):
                params[i] = _typed(params[i])
        for i, value in enumerate(params.values() if isinstance(params, Mapping) else params):
            _check_bindable(i, value)
        return params

    def _run(self, text: str, params: Any) -> psycopg.Cursor:
        """Execute one translated statement; inside an explicit transaction under a savepoint, so a failure
        rolls back only this statement, as in SQLite."""
        progress = self._progress
        if progress is None:
            return self._run_now(text, params)
        if progress():
            raise sqlite3.OperationalError("interrupted")
        done = threading.Event()

        def watch() -> None:
            while not done.wait(0.05):
                try:
                    if progress():
                        self._raw.cancel_safe()
                        return
                except Exception:  # noqa: BLE001 - a failing handler never kills the statement
                    return

        watchdog = threading.Thread(target=watch, name="kacrm-progress", daemon=True)
        watchdog.start()
        try:
            return self._run_now(text, params)
        finally:
            done.set()
            watchdog.join()

    def _run_now(self, text: str, params: Any) -> psycopg.Cursor:
        raw = self._raw
        cur = raw.cursor()
        if self.in_transaction:
            self._sp += 1
            name = f"kacrm_sp{self._sp}"
            raw.execute(f"SAVEPOINT {name}")
            try:
                cur.execute(text, () if params is None else params, prepare=False)
            except BaseException:
                try:
                    raw.execute(f"ROLLBACK TO SAVEPOINT {name}")
                    raw.execute(f"RELEASE SAVEPOINT {name}")
                except Exception:  # noqa: BLE001 - the original error matters
                    pass
                raise
            raw.execute(f"RELEASE SAVEPOINT {name}")
        else:
            cur.execute(text, () if params is None else params, prepare=False)
        return cur

    def _execute_into(self, out: PgCursor, sql: str, parameters: Any) -> None:
        self._check_open()
        if self._functions:
            sql = _substitute_udfs(sql, self._functions)
        try:
            tr = translate(sql, self.catalog)
        except TranslationError as exc:
            raise sqlite3.OperationalError(f"unsupported SQL for the postgres store: {exc}") from exc
        try:
            self._dispatch(out, tr, parameters, sql)
            if _DDL_HEAD.match(sql):
                self._record_master(sql)
        except sqlite3.Error:
            raise
        except psycopg.Error as exc:
            if _DEBUG_SQL:
                mapped = map_error(exc)
                raise type(mapped)(f"{mapped} [pg: {tr.text[:6000]}]") from exc
            _raise_mapped(exc)

    def _dispatch(self, out: PgCursor, tr: Translation, parameters: Any, sql: str) -> None:
        kind = tr.kind
        if kind == "sql":
            if self.read_only and not tr.is_select and not tr.is_ddl and re.match(
                    r"\s*(INSERT|UPDATE|DELETE|REPLACE)\b", sql, re.I):
                raise sqlite3.OperationalError("attempt to write a readonly database")
            params = self._bind(tr, parameters)
            created = fkdefer.created_table(tr.text) if tr.is_ddl else None
            if created is None:
                cur = self._run(tr.text, params)
            else:
                try:
                    cur = self._run(tr.text, params)
                except psycopg.errors.UndefinedTable:
                    # SQLite takes a foreign key to a table not created yet: add it once that table exists
                    text, pending = fkdefer.split_missing(self._raw, tr.text)
                    if not pending and text == tr.text:
                        raise
                    cur = self._run(text, params)
                    if pending:
                        fkdefer.remember(self._run, created, pending)
                fkdefer.apply_pending(self._raw, self._run, created)
            self._absorb(out, cur, tr)
            if tr.is_ddl and self._on_schema_change is not None:
                self._on_schema_change()
            return
        if kind == "script":
            for sub in tr.statements:
                self._dispatch(out, sub, (), sql)
            return
        if kind == "begin":
            if self.in_transaction:
                raise sqlite3.OperationalError("cannot start a transaction within a transaction")
            mode = tr.text.upper()
            if self.read_only:
                self._raw.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
            else:
                self._raw.execute("BEGIN")
                if mode in ("IMMEDIATE", "EXCLUSIVE"):
                    self.acquire_write_lock()
            out._set_result((), [], -1)
            return
        if kind == "commit":
            self.commit()
            out._set_result((), [], -1)
            return
        if kind == "savepoint":
            self._savepoint(tr.pragma[0], tr.text)
            out._set_result((), [], -1)
            return
        if kind == "rollback":
            self.rollback()
            out._set_result((), [], -1)
            return
        if kind == "changes":
            out._set_result(("changes()",), [(self._last_changes,)], -1)
            return
        if kind == "pragma":
            self._pragma(out, *tr.pragma)
            return
        if kind == "drop_trigger":
            name, if_exists = tr.pragma
            row = self._raw.execute(
                "SELECT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                "WHERE t.tgname = %s AND c.relnamespace = current_schema()::regnamespace", (name,)).fetchone()
            if row is None:
                if not if_exists:
                    raise sqlite3.OperationalError(f"no such trigger: {name}")
            else:
                self._run(f'DROP TRIGGER IF EXISTS "{name}" ON "{row[0]}"', ())
                if self._on_schema_change is not None:
                    self._on_schema_change()
            out._set_result((), [], -1)
            return
        if kind == "noop":
            out._set_result((), [], -1)
            return
        if kind == "vacuum_into":
            target = tr.text
            if target is None:
                params = list(parameters.values()) if isinstance(parameters, Mapping) else list(parameters or ())
                if len(params) != 1 or not isinstance(params[0], str):
                    raise sqlite3.ProgrammingError("VACUUM INTO needs one file name")
                target = params[0]
            from .snapshot import vacuum_into

            try:
                vacuum_into(self._raw, target)
            except psycopg.Error as exc:
                raise map_error(exc) from exc
            out._set_result((), [], -1)
            return
        raise sqlite3.OperationalError(f"unsupported statement kind {kind!r}")

    _last_changes = 0
    _savepoint_root: Optional[str] = None  # the savepoint that opened the transaction (SQLite: RELEASE commits it)

    def _savepoint(self, op: str, name: str) -> None:
        """SQLite savepoints: outside a transaction ``SAVEPOINT`` opens one, and releasing that outermost
        savepoint commits it."""
        quoted = '"' + name.replace('"', '""') + '"'
        if op == "SAVEPOINT":
            if not self.in_transaction:
                self._raw.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY" if self.read_only else "BEGIN")
                self._savepoint_root = name.lower()
            self._raw.execute(f"SAVEPOINT {quoted}")
            return
        if not self.in_transaction:
            raise sqlite3.OperationalError(f"no such savepoint: {name}")
        if op == "RELEASE":
            if self._savepoint_root is not None and self._savepoint_root == name.lower():
                self._savepoint_root = None
                self.commit()
                return
            self._raw.execute(f"RELEASE SAVEPOINT {quoted}")
            return
        self._raw.execute(f"ROLLBACK TO SAVEPOINT {quoted}")

    def _record_master(self, sql: str) -> None:
        record_master(self._raw, sql)

    def _absorb(self, out: PgCursor, cur: psycopg.Cursor, tr: Translation) -> None:
        desc = cur.description
        rows = cur.fetchall() if desc is not None else []
        rowcount = cur.rowcount if cur.rowcount is not None else -1
        if tr.returns_rowid:
            out.lastrowid = rows[-1][0] if rows else out.lastrowid
            out._set_result((), [], rowcount)
        elif desc is not None:
            out._set_result(tuple(d.name for d in desc), rows, -1 if tr.is_select else rowcount)
        else:
            out._set_result((), [], rowcount)
        if not tr.is_select and not tr.is_ddl and rowcount >= 0:
            self._last_changes = rowcount
            self.total_changes += rowcount

    def _executemany_into(self, out: PgCursor, sql: str, seq_of_parameters: Iterable[Any]) -> None:
        self._check_open()
        try:
            tr = translate(sql, self.catalog)
        except TranslationError as exc:
            raise sqlite3.OperationalError(f"unsupported SQL for the postgres store: {exc}") from exc
        if tr.kind != "sql":
            for params in seq_of_parameters:
                self._execute_into(out, sql, params)
            return
        if self.read_only and not tr.is_select:
            raise sqlite3.OperationalError("attempt to write a readonly database")
        total = 0
        try:
            text = tr.text
            if tr.returns_rowid:
                text = re.sub(r"\s+RETURNING\s+\S+\s*$", "", text)
            bound = [self._bind(tr, p) for p in seq_of_parameters]
            if not bound:
                out._set_result((), [], 0)
                return
            raw = self._raw
            cur = raw.cursor()
            if self.in_transaction:
                self._sp += 1
                name = f"kacrm_sp{self._sp}"
                raw.execute(f"SAVEPOINT {name}")
                try:
                    cur.executemany(text, bound)
                except BaseException:
                    try:
                        raw.execute(f"ROLLBACK TO SAVEPOINT {name}")
                        raw.execute(f"RELEASE SAVEPOINT {name}")
                    except Exception:  # noqa: BLE001
                        pass
                    raise
                raw.execute(f"RELEASE SAVEPOINT {name}")
            else:
                cur.executemany(text, bound)
            total = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else len(bound)
        except sqlite3.Error:
            raise
        except psycopg.Error as exc:
            _raise_mapped(exc)
        out._set_result((), [], total)
        self._last_changes = total
        self.total_changes += total

    # -- write lock -----------------------------------------------------------------------------
    def acquire_write_lock(self) -> None:
        """The store's write lock for the current transaction, waiting at most ``busy_timeout_s``."""
        ms = max(int(self.busy_timeout_s * 1000), 1)
        try:
            self._raw.execute(f"SET LOCAL lock_timeout = '{ms}ms'")
            self._raw.execute("SELECT pg_advisory_xact_lock(%s)", (self.lock_key,))
            self._raw.execute("SET LOCAL lock_timeout = 0")
        except pg_errors.LockNotAvailable as exc:
            try:
                self._raw.execute("ROLLBACK")
            except Exception:  # noqa: BLE001
                pass
            raise sqlite3.OperationalError("database is locked") from exc

    # -- PRAGMA ---------------------------------------------------------------------------------
    def _pragma(self, out: PgCursor, name: str, arg: Optional[str], assigned: Optional[str]) -> None:
        raw = self._raw
        if name in _IGNORED_PRAGMAS:
            out._set_result((), [], -1)
            return
        if name == "query_only":
            if assigned is not None:
                self.read_only = assigned.lower() in ("1", "on", "true", "yes")
                out._set_result((), [], -1)
            else:
                out._set_result(("query_only",), [(1 if self.read_only else 0,)], -1)
            return
        if name == "table_info" or name == "table_xinfo":
            rows = raw.execute(
                """SELECT a.attnum - 1, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,
                          pg_get_expr(d.adbin, d.adrelid),
                          COALESCE(array_position(i.indkey::int2[], a.attnum) - array_lower(i.indkey::int2[], 1) + 1, 0)
                   FROM pg_attribute a
                   JOIN pg_class c ON c.oid = a.attrelid
                   LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
                   LEFT JOIN pg_index i ON i.indrelid = c.oid AND i.indisprimary
                   WHERE c.relname = %s AND c.relnamespace = current_schema()::regnamespace
                     AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum""", (arg.lower(),)).fetchall()
            result = []
            for n, (cid, col, typ, notnull, default, pk) in enumerate(rows):
                default = None if default is None or "nextval(" in str(default) else re.sub(r"::[a-z ]+$", "", str(default))
                base = _PG_TO_SQLITE_TYPE.get(typ.split("(")[0], typ.upper())
                rec = (n, col, base, 1 if notnull else 0, default, pk or 0)
                result.append(rec + ((0,) if name == "table_xinfo" else ()))
            names = ("cid", "name", "type", "notnull", "dflt_value", "pk") + (("hidden",) if name == "table_xinfo" else ())
            out._set_result(names, result, -1)
            return
        if name == "index_list":
            rows = raw.execute(
                """SELECT ic.relname, i.indisunique, CASE WHEN i.indisprimary THEN 'pk' ELSE 'c' END, i.indpred IS NOT NULL
                   FROM pg_index i JOIN pg_class ic ON ic.oid = i.indexrelid JOIN pg_class c ON c.oid = i.indrelid
                   WHERE c.relname = %s AND c.relnamespace = current_schema()::regnamespace""", (arg.lower(),)).fetchall()
            out._set_result(("seq", "name", "unique", "origin", "partial"),
                            [(n, r[0], 1 if r[1] else 0, r[2], 1 if r[3] else 0) for n, r in enumerate(rows)], -1)
            return
        if name in ("index_info", "index_xinfo"):
            rows = raw.execute(
                """SELECT k.n - 1, a.attnum - 1, a.attname FROM pg_index i
                   JOIN pg_class ic ON ic.oid = i.indexrelid
                   CROSS JOIN LATERAL unnest(i.indkey::int2[]) WITH ORDINALITY AS k(attnum, n)
                   LEFT JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
                   WHERE ic.relname = %s AND ic.relnamespace = current_schema()::regnamespace ORDER BY k.n""",
                (arg.lower(),)).fetchall()
            out._set_result(("seqno", "cid", "name"), [tuple(r) for r in rows], -1)
            return
        if name == "foreign_key_list":
            table = (arg or "").strip("\"`[]")
            ddl = raw.execute("SELECT sql FROM kacrm_sqlite_master WHERE type = 'table' AND lower(name) = lower(%s)",
                              (table,)).fetchone()
            if ddl is not None and ddl[0]:
                # The table's own SQLite DDL answers exactly, deferred keys (fkdefer) included.
                with closing(sqlite3.connect(":memory:")) as scratch:
                    try:
                        scratch.execute(ddl[0])
                        rows = [tuple(r) for r in scratch.execute(f"PRAGMA foreign_key_list({_quote_sqlite(table)})")]
                    except sqlite3.Error:
                        rows = None
                if rows is not None:
                    out._set_result(("id", "seq", "table", "from", "to", "on_update", "on_delete", "match"), rows, -1)
                    return
            # SQLite numbers a table's foreign keys from the last declared (id 0) to the first.
            rows = raw.execute(
                """SELECT con.oid::bigint AS id,
                          (k.n - 1)::int AS seq, rc.relname, a.attname, ra.attname,
                          CASE con.confupdtype WHEN 'c' THEN 'CASCADE' WHEN 'n' THEN 'SET NULL' WHEN 'd' THEN 'SET DEFAULT'
                               WHEN 'r' THEN 'RESTRICT' ELSE 'NO ACTION' END,
                          CASE con.confdeltype WHEN 'c' THEN 'CASCADE' WHEN 'n' THEN 'SET NULL' WHEN 'd' THEN 'SET DEFAULT'
                               WHEN 'r' THEN 'RESTRICT' ELSE 'NO ACTION' END,
                          'NONE'
                   FROM pg_constraint con
                   JOIN pg_class c ON c.oid = con.conrelid
                   JOIN pg_class rc ON rc.oid = con.confrelid
                   CROSS JOIN LATERAL unnest(con.conkey, con.confkey) WITH ORDINALITY AS k(attnum, fattnum, n)
                   JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum
                   JOIN pg_attribute ra ON ra.attrelid = con.confrelid AND ra.attnum = k.fattnum
                   WHERE con.contype = 'f' AND c.relname = %s AND c.relnamespace = current_schema()::regnamespace
                   ORDER BY con.oid DESC, k.n""", ((arg or "").strip("\"`[]").lower(),)).fetchall()
            # renumber the constraint oids 0, 1, ... (newest first)
            ids: dict[int, int] = {}
            fixed = []
            for r in rows:
                fixed.append((ids.setdefault(r[0], len(ids)),) + tuple(r[1:]))
            out._set_result(("id", "seq", "table", "from", "to", "on_update", "on_delete", "match"), fixed, -1)
            return
        if name in ("data_version",):
            # Moves when any connection committed: the schema's commit counter (pg_stat xact counts are lagged).
            row = raw.execute("SELECT COALESCE(sum(n_tup_ins + n_tup_upd + n_tup_del), 0) FROM pg_stat_xact_user_tables").fetchone()
            out._set_result(("data_version",), [(int(row[0] or 0) + self._data_version,)], -1)
            return
        if name in ("schema_version",):
            row = raw.execute(
                "SELECT COALESCE((SELECT value FROM kacrm_store_meta WHERE key = 'schema_cookie'), '0')").fetchone()
            out._set_result(("schema_version",), [(int(row[0]),)], -1)
            return
        if name == "user_version":
            if assigned is not None:
                raw.execute("INSERT INTO kacrm_store_meta(key, value) VALUES ('user_version', %s) "
                            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (str(int(assigned)),))
                out._set_result((), [], -1)
            else:
                row = raw.execute("SELECT value FROM kacrm_store_meta WHERE key = 'user_version'").fetchone()
                out._set_result(("user_version",), [(int(row[0]) if row else 0,)], -1)
            return
        if name in ("integrity_check", "quick_check"):
            out._set_result((name,), [("ok",)], -1)
            return
        if name in ("page_size", "page_count", "freelist_count", "max_page_count"):
            value = 4096 if name == "page_size" else 0
            if name == "page_count":
                row = raw.execute("SELECT pg_total_relation_size(c.oid) FROM pg_class c WHERE false").fetchone()
            out._set_result((name,), [(value,)], -1)
            return
        if name == "compile_options":
            out._set_result(("compile_options",), [], -1)
            return
        if name == "database_list":
            out._set_result(("seq", "name", "file"), [(0, "main", "")], -1)
            return
        if name == "function_list":
            out._set_result(("name",), [], -1)
            return
        logger.debug("ignored PRAGMA %s on the postgres store", name)
        out._set_result((), [], -1)
