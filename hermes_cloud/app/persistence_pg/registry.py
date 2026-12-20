"""Process-wide registry of postgres store holders: one shared ``PgStoreHolder`` per profile schema, refcounted,
as ``persistence.sqlite._registry`` shares one SQLite holder per file."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from .holder import PgStoreHolder

_lock = threading.Lock()
_holders: dict[str, "PgStoreHolder"] = {}
_instances: dict[str, int] = {}


def note_store_instance(db_path: Path, instance: int) -> None:
    """Record the instance id of the store a holder for *db_path* opened."""
    with _lock:
        _instances[str(Path(db_path).resolve())] = instance


def fileless_reader(path: Path):
    """A read connection on the live store this process holds for *path* (its holder's read context), else None."""
    key = str(Path(path).resolve())
    with _lock:
        holder = next((h for h in _holders.values() if not h._closed and str(h.db_path.resolve()) == key), None)
    return None if holder is None else holder._read_ctx()


def fileless_identity(path: Path) -> "tuple[str, int, int] | None":
    """``file_identity`` for a store this process opened on postgres: ``(path, 0, store instance)``."""
    key = str(Path(path).resolve())
    with _lock:
        instance = _instances.get(key)
    return None if instance is None else (key, 0, instance)
_refs: dict[int, int] = {}


def acquire(db_path: Path, *, dsn: str, schema: str, home_key: str) -> "PgStoreHolder":
    from .holder import PgStoreHolder

    with _lock:
        holder = _holders.get(schema)
        if holder is not None and not holder._closed:
            _refs[id(holder)] = _refs.get(id(holder), 0) + 1
            return holder
    fresh = PgStoreHolder(db_path, dsn=dsn, schema=schema, home_key=home_key)
    fresh._shared_registry_owned = True
    with _lock:
        holder = _holders.get(schema)
        if holder is not None and not holder._closed:
            _refs[id(holder)] = _refs.get(id(holder), 0) + 1
            loser = fresh
        else:
            _holders[schema] = holder = fresh
            _refs[id(fresh)] = 1
            loser = None
    if loser is not None:
        loser._shared_registry_owned = False
        loser._physical_close()
    return holder


def release(holder: "PgStoreHolder") -> bool:
    """Drop one reference; the last one closes the holder. True when it closed."""
    with _lock:
        count = _refs.get(id(holder), 0) - 1
        if count > 0:
            _refs[id(holder)] = count
            return False
        _refs.pop(id(holder), None)
        if _holders.get(holder.schema) is holder:
            del _holders[holder.schema]
    holder._shared_registry_owned = False
    holder._physical_close()
    return True


def release_or_close(holder: "PgStoreHolder") -> None:
    if holder._shared_registry_owned:
        release(holder)
    else:
        holder._physical_close()


def close_all() -> int:
    with _lock:
        holders = list(_holders.values())
        _holders.clear()
        _refs.clear()
    for holder in holders:
        holder._shared_registry_owned = False
        holder._closed_by_close_all = True
        holder._physical_close()
    return len(holders)


def close_all_under(directory: str | Path) -> int:
    root = Path(directory).resolve()
    with _lock:
        doomed = [h for h in _holders.values() if root == h.db_path.parent.resolve() or root in h.db_path.parent.resolve().parents]
        for h in doomed:
            _holders.pop(h.schema, None)
            _refs.pop(id(h), None)
    for h in doomed:
        h._shared_registry_owned = False
        h._physical_close()
    return len(doomed)
