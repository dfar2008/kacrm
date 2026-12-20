"""``PgStoreHolder``: upstream's ``StoreHolder`` contract over one postgres profile schema.

Upstream's repositories reach their store only through the holder (``_execute_write``, ``_read_ctx``,
``_read_one`` / ``_read_all``, ``_conn`` under ``_lock``, ``get_meta`` / ``set_meta``, the token writer ...).
This subclass keeps every one of those entry points and their semantics and replaces the SQLite file
machinery under them:

* the writer is one ``PgConnection`` used under ``_lock`` (as the SQLite writer); ``BEGIN IMMEDIATE`` takes
  the profile's advisory write lock, so writers in every process serialize as on one SQLite file;
* reads borrow pooled read-only connections (REPEATABLE READ inside a ``transcript_read_snapshot``);
* file identity, WAL generations, checkpoints, quarantine and FTS maintenance do not exist here and are no-ops;
* FTS stays disabled (``_fts_enabled`` False): search uses upstream's LIKE path.

The token writer, meta helpers, ``_write_sql`` / ``_write_rowcount`` / ``_read_one`` / ``_read_all``,
``transcript_read_snapshot`` and ``_write_generation`` are inherited unchanged.
"""

from __future__ import annotations

import logging
import os
import queue
import random
import sqlite3
import threading
import time
import weakref
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Generator, Optional, TypeVar

import psycopg

from persistence.core.errors import CompressionInProgress
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._state.write import WriterMutexTimeout, write_site, writer_mutex_until

from .compat import ensure_compat
from .facade import PgConnection, configure_adapters
from .registry import note_store_instance
from .schema import ensure_profile_schema, lock_key_for, reference_schema

try:  # the compression lease error lives with the conversation store
    from persistence.sqlite._state.errors import SessionCompressionInProgressError
except ImportError:  # pragma: no cover - older trees
    class SessionCompressionInProgressError(Exception):  # type: ignore[no-redef]
        pass

logger = logging.getLogger("kacrm.persistence_pg")

T = TypeVar("T")

__all__ = ["PgStoreHolder"]

_READ_POOL_MAX = int(os.environ.get("KACRM_PG_READ_POOL", "4") or 4)


def _dsn_key(dsn: str) -> str:
    return dsn.split("@")[-1]


class _ReadBudget:
    """What upstream's code reads of a SQLite file's read budget: search permits (long searches leave pooled
    readers for ordinary reads) and no-op accounting."""

    def __init__(self) -> None:
        self.search_permits = threading.BoundedSemaphore(max(1, _READ_POOL_MAX // 2))
        self.permits = threading.BoundedSemaphore(_READ_POOL_MAX)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("note_") or name.startswith("notify_") or name in ("register", "unregister"):
            return lambda *a, **k: None
        raise AttributeError(name)


class PgStoreHolder(StoreHolder):
    """One profile store on postgres; see the module docstring."""

    sql_python_functions = False  # SQL cannot call back into Python (upstream reads take their Python paths)
    _CHECKPOINT_EVERY_N_WRITES = 1 << 62  # never: postgres has no WAL file to checkpoint
    _FTS_MERGE_EVERY_N_WRITES = 1 << 62

    def __init__(self, db_path: Path, read_only: bool = False, *, dsn: str, schema: str, home_key: str,
                 creation_site: Optional[str] = None, read_patience_s: Optional[float] = None, **_ignored: Any):
        self.db_path = Path(db_path)
        self.read_only = read_only
        self.dsn = dsn
        self.schema = schema
        self.home_key = home_key
        self.lock_key = lock_key_for(schema)
        self._read_busy_timeout_s = 5.0 if read_patience_s is None else read_patience_s
        self._check_drift = False
        self._record_init_error = True
        self._creation_site = creation_site or "kacrm.persistence_pg"
        self._lock = threading.Lock()
        self._read_pool: queue.LifoQueue = queue.LifoQueue(maxsize=_READ_POOL_MAX)
        self._read_slots = threading.BoundedSemaphore(_READ_POOL_MAX)
        self._read_budget = _ReadBudget()
        self._thread_read_conn = threading.local()
        self._read_conns_lock = threading.Lock()
        self._read_conns_closed = False
        self._read_open_failed_at = 0.0
        self._wal_active, self._write_count = True, 0
        self._db_file_identity = None
        self._db_file_application_id = 0
        self._db_sidecar_identity = {}
        self._db_replaced = self._db_wal_generation_lost = False
        self._retired_generation_capture = None
        self._retired_capture_lock = threading.Lock()
        self._retire_connection = None
        self._connection_pinned = False
        self._wal_lock_guard = {}
        self._db_corrupt, self._db_corrupt_reason = False, ""
        self._fts_usermerge_floor_applied = True
        # No FTS5 index on postgres: the store reads as "FTS detached", so upstream's search takes its canonical
        # LIKE route (the FTS boolean subset compiled to LIKE) and never schedules an index rebuild.
        self._fts_enabled = self._trigram_available = False
        self._fts_stale = True
        self._fts_unavailable_warned = True
        self._trigram_unavailable_warned = True
        self._fts_deferred_holder_pids = None
        self._fts_stale_retry_after = float("inf")
        self._fts_stale_retry_interval = 0.0
        self._message_columns_cache = None
        self._snapshot_pins = threading.local()
        self._conn: Optional[PgConnection] = None
        self._writer_owner = None
        self._token_queue = deque()
        self._token_queue_cond = threading.Condition(threading.Lock())
        self._token_writer_thread = None
        self._token_writer_stop = self._token_writer_busy = False
        self._token_atexit_hook = None
        self._shared_registry_owned = False
        self._closed = False
        self._catalog = reference_schema().catalog
        self._conn = self._connect(read_only=read_only, bootstrap=True)

    # ── connections ──────────────────────────────────────────────────────────────────────────

    def _schema_changed(self) -> None:
        conn = self._conn
        if conn is None or conn.closed:
            return
        try:
            conn.raw.execute(
                "UPDATE kacrm_store_meta SET value = (value::bigint + 1)::text WHERE key = 'schema_cookie'")
        except psycopg.Error:
            logger.debug("schema cookie bump failed", exc_info=True)

    def _connect(self, *, read_only: bool, bootstrap: bool = False) -> PgConnection:
        try:
            raw = psycopg.connect(self.dsn, autocommit=True, prepare_threshold=None,
                                  application_name="kacrm-hermes-state")
        except psycopg.Error as exc:
            raise sqlite3.OperationalError(f"unable to open database file (postgres: {exc})") from exc
        try:
            configure_adapters(raw)
            raw.execute("SET TIME ZONE 'UTC'")
            if bootstrap:
                ensure_compat(raw, _dsn_key(self.dsn))
                if not read_only:
                    ensure_profile_schema(raw, self.schema, home_key=self.home_key,
                                          profile_path=str(self.db_path.parent))
            raw.execute(f'SET search_path TO "{self.schema}", sqlite_compat, public')
            if read_only or bootstrap:
                exists = raw.execute("SELECT to_regclass('kacrm_store_meta') IS NOT NULL").fetchone()[0]
                if not exists:
                    raise sqlite3.OperationalError(
                        f"unable to open database file (postgres schema {self.schema} does not exist)")
                row = raw.execute("SELECT value FROM kacrm_store_meta WHERE key = 'instance'").fetchone()
                if row is not None:
                    note_store_instance(self.db_path, int(row[0]))
        except BaseException:
            raw.close()
            raise
        conn = PgConnection(raw, schema=self.schema, lock_key=self.lock_key, catalog=self._catalog,
                            busy_timeout_s=1.0, read_only=read_only,
                            on_schema_change=None if read_only else self._schema_changed)
        conn.row_factory = sqlite3.Row
        return conn

    def _open_writer(self) -> None:  # pragma: no cover - __init__ connects directly
        self._conn = self._connect(read_only=False, bootstrap=True)

    def _open_read_only(self) -> None:  # pragma: no cover
        self._conn = self._connect(read_only=True, bootstrap=True)

    def _reopen_after_close_locked(self, context: str = "write") -> PgConnection:
        if self._closed:
            raise sqlite3.ProgrammingError(f"SessionDB for {self.db_path} is closed")
        self._conn = self._connect(read_only=self.read_only)
        return self._conn

    def _writer(self) -> PgConnection:
        conn = self._conn
        if conn is None or conn.closed:
            conn = self._reopen_after_close_locked()
        return conn

    # ── reads ────────────────────────────────────────────────────────────────────────────────

    def _checkout_read_conn(self) -> Optional[PgConnection]:
        if self._read_conns_closed:
            return None
        try:
            conn = self._read_pool.get_nowait()
            if not conn.closed:
                return conn
            self._read_slots.release()
        except queue.Empty:
            pass
        if not self._read_slots.acquire(blocking=False):
            return None
        try:
            return self._connect(read_only=True)
        except Exception:
            self._read_slots.release()
            logger.warning("postgres read connection failed for %s; reading on the writer", self.schema, exc_info=True)
            return None

    def _return_read_conn(self, conn: PgConnection) -> None:
        if conn.in_transaction:
            try:
                conn.rollback()
            except sqlite3.Error:
                conn.close()
        if conn.closed or self._read_conns_closed:
            conn.close()
            self._read_slots.release()
            return
        try:
            self._read_pool.put_nowait(conn)
        except queue.Full:
            conn.close()
            self._read_slots.release()

    def _close_read_conn(self, conn) -> None:
        try:
            conn.close()
        finally:
            try:
                self._read_slots.release()
            except ValueError:
                pass

    def _evict_one_idle_read_conn(self) -> bool:
        try:
            conn = self._read_pool.get_nowait()
        except queue.Empty:
            return False
        self._close_read_conn(conn)
        return True

    @contextmanager
    def _read_ctx_gen(self, *, reopen: bool = True, pooled_only: bool = False) -> Generator[Optional[PgConnection], None, None]:
        pinned = self._pinned_read_conn()
        if pinned is not None:
            yield pinned
            return
        active = getattr(self._thread_read_conn, "conn", None)
        if active is not None:
            self._thread_read_conn.depth = getattr(self._thread_read_conn, "depth", 0) + 1
            try:
                yield active
            finally:
                self._thread_read_conn.depth -= 1
            return
        if self._closed and not reopen:
            raise sqlite3.ProgrammingError(f"SessionDB for {self.db_path} is closed")
        self._log_reopen_notice("read")
        conn = self._checkout_read_conn()
        if conn is not None:
            self._thread_read_conn.conn = conn
            self._thread_read_conn.depth = 1
            try:
                yield conn
            finally:
                self._thread_read_conn.conn = None
                self._thread_read_conn.depth = 0
                self._return_read_conn(conn)
            return
        if pooled_only:
            yield None
            return
        with self._lock:
            if self._conn is None and not reopen:
                raise sqlite3.ProgrammingError(f"SessionDB for {self.db_path} is closed")
            yield self._writer()

    @contextmanager
    def _read_ctx_with_timeout(self, busy_timeout_s: float) -> Generator[PgConnection, None, None]:
        with self._read_ctx() as conn:
            yield conn

    def _read_retrying_ioerr(self, fn: Callable[[Any], T]) -> T:
        for attempt in range(3):
            try:
                with self._read_ctx() as conn:
                    return fn(conn)
            except sqlite3.OperationalError as exc:
                if attempt >= 2 or "disk i/o error" not in str(exc).lower():
                    raise
                time.sleep(0.05)
        raise AssertionError("unreachable")  # pragma: no cover

    # ── writes ───────────────────────────────────────────────────────────────────────────────

    def _execute_write(self, fn: Callable[[Any], T], patience_s: Optional[float] = None) -> T:
        """Run *fn(conn)* in one transaction holding the store's write lock; commit here (callers must not).
        Lock contention (in-process mutex, cross-process advisory lock, serialization failures) retries the
        WHOLE callback with jitter until *patience_s*, as upstream's SQLite writer does."""
        if self.read_only:
            raise sqlite3.OperationalError("attempt to write a readonly database")
        self._log_reopen_notice("write")
        if patience_s is None:
            patience_s = self._WRITE_PATIENCE_S
        deadline = time.monotonic() + patience_s
        compression_deadline: Optional[float] = None
        while True:
            fn_started = False
            try:
                with writer_mutex_until(self._lock, deadline, db=self, site=write_site(fn)):
                    conn = self._writer()
                    if conn.in_transaction:  # a previous failure left one open
                        conn.rollback()
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        fn_started = True
                        result = fn(conn)
                        conn.commit()
                    except BaseException:
                        try:
                            conn.rollback()
                        except Exception:  # noqa: BLE001 - the original error is re-raised
                            pass
                        raise
                self._write_count += 1
                return result
            except WriterMutexTimeout:
                raise
            except (SessionCompressionInProgressError, CompressionInProgress):
                if compression_deadline is None:
                    compression_deadline = min(time.monotonic() + self._COMPRESSION_BUSY_WAIT_S, deadline)
                if self._sleep_before_write_retry(compression_deadline, self._COMPRESSION_BUSY_WAIT_S):
                    continue
                raise
            except sqlite3.OperationalError as exc:
                message = str(exc).lower()
                if "database is locked" in message and self._sleep_before_write_retry(deadline, patience_s):
                    continue
                if "disk i/o error" in message and not fn_started:
                    with self._lock:
                        self._drop_writer_locked()
                    if self._sleep_before_write_retry(deadline, patience_s):
                        continue
                if "database is locked" in message:
                    raise sqlite3.OperationalError(
                        f"database is locked (another Hermes process held the state store write lock for over "
                        f"{patience_s:.0f}s; the database itself is healthy)") from exc
                if "disk i/o error" in message:
                    with self._lock:
                        self._drop_writer_locked()
                raise

    def _drop_writer_locked(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            conn.close()

    # ── SQLite file machinery: none on postgres ──────────────────────────────────────────────

    def _record_db_file_identity(self) -> None:
        pass

    def _ensure_db_file_generation(self) -> None:
        pass

    def _db_file_was_replaced(self) -> bool:
        return False

    def _wal_generation_was_lost(self) -> bool:
        return False

    def _halt_if_db_generation_changed(self) -> None:
        pass

    def _raise_if_db_replaced(self) -> None:
        pass

    def _raise_if_db_corrupt(self, *, storage: bool = False) -> None:
        pass

    def _try_wal_checkpoint(self) -> None:
        pass

    def _disable_close_time_checkpoint(self) -> bool:
        return True

    def _settle_lost_generation_locked(self) -> bool:
        return False

    def _quarantine_reason(self) -> Optional[str]:
        return None

    def _foreign_state_db_holders(self) -> list:
        return []

    def _handle_quarantine_if_invalid(self, already_locked: bool = False) -> None:
        pass

    def _release_thread_read_conn(self) -> None:
        pass

    # ── lifecycle ────────────────────────────────────────────────────────────────────────────

    def close(self):
        if self._shared_registry_owned:
            from . import registry

            registry.release(self)
            return
        self._physical_close()

    def _physical_close(self) -> None:
        if self._closed:
            return
        self._stop_token_writer()
        hook, self._token_atexit_hook = self._token_atexit_hook, None
        if hook is not None:
            import atexit

            atexit.unregister(hook)
        with self._read_conns_lock:
            self._read_conns_closed = True
        while self._evict_one_idle_read_conn():
            pass
        with self._lock:
            self._closed = True
            conn, self._conn = self._conn, None
            if conn is not None:
                conn.close()

    def __del__(self) -> None:
        conn = self.__dict__.get("_conn")
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 - finalizer never raises
                pass
