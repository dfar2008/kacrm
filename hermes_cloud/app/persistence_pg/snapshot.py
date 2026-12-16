"""``VACUUM INTO 'file'`` for a postgres-backed KaCRM state store: a real SQLite copy of the profile schema.

Upstream takes a ``VACUUM INTO`` snapshot before destructive maintenance (clean-markers, imports). The profile
schema's ``kacrm_sqlite_master`` keeps every object's original SQLite DDL, so the snapshot is the same store a
SQLite build would have written: tables are created from that DDL, filled from postgres, then indexes, views and
triggers follow (an object SQLite cannot build there, such as an FTS trigger without its table, is skipped).
"""

from __future__ import annotations

import logging
import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_BATCH = 2000


def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, memoryview):
        return bytes(value)
    return value


def vacuum_into(raw: Any, path: str) -> None:
    """Write the current schema's store to a new SQLite file at ``path`` (SQLite refuses an existing one)."""
    target = Path(path)
    if target.exists() and target.stat().st_size > 0:
        raise sqlite3.OperationalError("output file already exists")
    objects = raw.execute(
        "SELECT type, name, sql FROM kacrm_sqlite_master WHERE sql IS NOT NULL ORDER BY seq").fetchall()
    out = sqlite3.connect(str(target), isolation_level=None)
    try:
        out.execute("PRAGMA journal_mode=OFF")
        out.execute("PRAGMA synchronous=OFF")
        out.execute("BEGIN")
        for kind, name, sql in objects:
            if kind != "table" or sql.lstrip().upper().startswith("CREATE VIRTUAL"):
                continue
            out.execute(sql)
            cur = raw.execute(f'SELECT * FROM "{name}"')
            cols = [d.name for d in cur.description or ()]
            if not cols:
                continue
            insert = (f'INSERT INTO "{name}" (' + ", ".join(f'"{c}"' for c in cols) + ") VALUES ("
                      + ", ".join("?" for _ in cols) + ")")
            while True:
                rows = cur.fetchmany(_BATCH)
                if not rows:
                    break
                out.executemany(insert, [tuple(_plain(v) for v in row) for row in rows])
        for kind, name, sql in objects:
            if kind == "table":
                continue
            try:
                out.execute(sql)
            except sqlite3.Error as exc:
                logger.debug("snapshot: skipped %s %s (%s)", kind, name, exc)
        out.execute("COMMIT")
    except BaseException:
        out.close()
        target.unlink(missing_ok=True)
        raise
    out.close()
