"""``PgBackend``: upstream's SQLite backend assembly with its stores on postgres.

The repositories, capability registration, ``SQLiteStore`` handles and error translation are upstream's own
(``persistence.sqlite``); only where a store's holder comes from differs: ``PgStoreHolder`` over the
profile's postgres schema instead of ``StoreHolder`` over ``state.db``. The physical admin doors (vacuum,
backup, file recovery ...) act on SQLite files and answer ``AdminUnsupported`` here.
"""

from __future__ import annotations

import dataclasses
import os
from pathlib import Path
from typing import Any, Mapping, Optional

from persistence import ProfileScope
from persistence.core.admin import PHYSICAL_ADMIN, AdminUnsupported
from persistence.sqlite import _backend as _sqlite_backend
# The package attribute, not ``_backend``'s: reading it first imports every repository module, whose import
# registers the repository on each store handle.
from persistence.sqlite import SQLiteBackend
from persistence.sqlite._backend import _home_bound, translated

from . import registry
from .holder import PgStoreHolder
from .schema import schema_name_for

__all__ = ["PgBackend", "resolve_dsn", "set_turn_meta", "PROVIDER"]

PROVIDER = "postgres"


def resolve_dsn(home: Optional[Path] = None) -> str:
    """The postgres DSN of the state store: ``persistence.postgres.dsn`` in the profile's config, else
    ``KACRM_STATE_DATABASE_URL``, else ``HERMES_CRM_DATABASE_URL`` or ``CRM_DATABASE_URL`` (the CRM's own
    database). A SQLAlchemy driver suffix (``postgresql+psycopg://``) is dropped."""
    dsn = None
    try:
        from hermes_cli.config import load_config_readonly

        section = load_config_readonly().get("persistence") or {}
        pg = section.get("postgres") if isinstance(section, dict) else None
        if isinstance(pg, dict) and pg.get("dsn"):
            dsn = str(pg["dsn"])
    except Exception:  # noqa: BLE001 - configuration is optional; the environment decides
        dsn = None
    dsn = (dsn or os.environ.get("KACRM_STATE_DATABASE_URL") or os.environ.get("HERMES_CRM_DATABASE_URL")
           or os.environ.get("CRM_DATABASE_URL"))
    if not dsn:
        raise ValueError("persistence.provider is postgres but no DSN is configured (persistence.postgres.dsn, "
                         "KACRM_STATE_DATABASE_URL, HERMES_CRM_DATABASE_URL or CRM_DATABASE_URL)")
    for prefix in ("postgresql+psycopg://", "postgresql+psycopg2://", "postgres+psycopg://"):
        if dsn.startswith(prefix):
            dsn = "postgresql://" + dsn[len(prefix):]
    return dsn


def set_turn_meta(store: Any, session_id: str, turn_meta: Mapping[str, Any]) -> bool:
    """KaCRM's per-turn timing (wall time, API and tool calls) on the session's latest assistant row, kept in
    ``kacrm_turn_meta`` beside upstream's ``messages`` (whose rows have no such column). False when the session
    has no assistant row yet."""
    import json

    payload = json.dumps(dict(turn_meta))

    def _write(conn: Any) -> bool:
        raw = conn.raw
        row = raw.execute("SELECT id FROM messages WHERE session_id = %s AND role = 'assistant' "
                          "ORDER BY id DESC LIMIT 1", (str(session_id),)).fetchone()
        if row is None:
            return False
        raw.execute("INSERT INTO kacrm_turn_meta (message_id, session_id, turn_meta) VALUES (%s, %s, %s::jsonb) "
                    "ON CONFLICT (message_id) DO UPDATE SET turn_meta = EXCLUDED.turn_meta, recorded_at = now()",
                    (row[0], str(session_id), payload))
        return True

    with translated():
        return bool(store.holder()._execute_write(_write))


def _profile_name(path: Path) -> str:
    home = path.parent
    return home.name if home.parent.name == "profiles" else "default"


class PgBackend(SQLiteBackend):
    """Every store one assembly was built for, each a postgres schema; see the module docstring."""

    def __init__(self, stores: Mapping[str, Path], *, read_only: bool = False, dsn: Optional[str] = None,
                 read_patience_s: Optional[float] = None, check_drift: bool = False,
                 record_init_error: bool = True) -> None:
        super().__init__(stores, read_only=read_only, read_patience_s=read_patience_s, check_drift=check_drift,
                         record_init_error=record_init_error)
        self.dsn = dsn or resolve_dsn()
        _install_fileless_hooks()
        self.capabilities = dataclasses.replace(self.capabilities, physical_admin=False, remote=True,
                                                cross_process=True, reopen_durability=True)

    def open(self, scope: ProfileScope) -> Any:
        store = super().open(scope)
        messages = getattr(store, "messages", None)
        if messages is not None and not hasattr(messages, "set_turn_meta"):
            messages.set_turn_meta = lambda session_id, turn_meta: set_turn_meta(store, session_id, turn_meta)
        return store

    def schema_for(self, key: str) -> str:
        return schema_name_for(key, _profile_name(self._stores[key]))

    def _usable(self, holder: Optional[PgStoreHolder]) -> bool:
        return holder is not None and not holder._closed and (self.read_only or holder._shared_registry_owned)

    def _holder(self, key: str, *, reacquire: bool = True, held: Optional[PgStoreHolder] = None) -> PgStoreHolder:
        path = self._stores[key]
        with self._lock:
            if self._closed:
                raise RuntimeError("SQLite backend used after close")
            if self._lent:
                return self._holders[key]
            current = self._holders.get(key)
            if held is not None and held is current and (self._usable(held) or not reacquire):
                return held
            if current is not None and (self._usable(current) or not reacquire):
                return current
        schema = self.schema_for(key)
        with translated(), _home_bound(path.parent):
            fresh = (PgStoreHolder(path, read_only=True, dsn=self.dsn, schema=schema, home_key=key,
                                   read_patience_s=self._read_patience_s)
                     if self.read_only
                     else registry.acquire(path, dsn=self.dsn, schema=schema, home_key=key))
        with self._lock:
            current = self._holders.get(key)
            if not self._closed and fresh is not current:
                if current is not None and current._closed_by_close_all:
                    fresh._reopen_notice = True
                self._holders[key] = fresh
                return fresh
            closed = self._closed
        registry.release_or_close(fresh)
        if closed:
            raise RuntimeError("SQLite backend used after close")
        return current

    def _release_holders(self) -> None:
        with self._lock:
            if self._lent:
                return
            holders = list(self._holders.values()) + self._retired
            self._holders.clear()
            self._retired = []
        for holder in holders:
            registry.release_or_close(holder)

    def open_store_admin(self, target: ProfileScope | Path, *, read_only: bool = True) -> Any:
        return AdminUnsupported(capability=PHYSICAL_ADMIN, backend_kind=PROVIDER)

    def open_profile_repair(self, scope: ProfileScope, *, read_only: bool) -> Any:
        return AdminUnsupported(capability=PHYSICAL_ADMIN, backend_kind=PROVIDER)


def _install_fileless_hooks() -> None:
    """The SQLite repositories key per-process setup caches on the database file's identity and open the file for a
    few cheap probes; a postgres store has no file, so they ask the registry instead
    (``persistence.sqlite._state.fileless``)."""
    try:
        from persistence.sqlite._state import fileless
    except ImportError:  # pragma: no cover - an upstream without the KaCRM hook
        return
    from .registry import fileless_identity, fileless_reader

    fileless.IDENTITY = fileless_identity
    fileless.READER = fileless_reader
