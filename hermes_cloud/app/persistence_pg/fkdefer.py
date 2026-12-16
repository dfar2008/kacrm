"""Foreign keys to tables that do not exist yet.

SQLite accepts ``FOREIGN KEY (...) REFERENCES t(...)`` when ``t`` does not exist (it is checked when written
to); postgres refuses the ``CREATE TABLE``. Upstream relies on it: the hosted-room driver creates its tables
before ``hosted_rooms`` exists in a profile store. Such a table is created without those constraints, which
wait in ``kacrm_pending_fk`` and are added when the referenced table is created.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

_IDENT = r'(?:"(?:[^"]|"")+"|[A-Za-z_][\w$]*)'
_ACTION = r"(?:\s+ON\s+(?:DELETE|UPDATE)\s+(?:CASCADE|RESTRICT|NO\s+ACTION|SET\s+NULL|SET\s+DEFAULT))*"
_DEFER = r"(?:\s+(?:NOT\s+)?DEFERRABLE(?:\s+INITIALLY\s+(?:DEFERRED|IMMEDIATE))?)?"
_REFS = rf"REFERENCES\s+({_IDENT})\s*(?:\([^()]*\))?{_ACTION}{_DEFER}"
_TABLE_FK = re.compile(rf",\s*(?:CONSTRAINT\s+{_IDENT}\s+)?FOREIGN\s+KEY\s*\([^()]*\)\s*{_REFS}", re.I | re.S)
_COLUMN_FK = re.compile(rf"\s+{_REFS}", re.I | re.S)
_CREATE = re.compile(rf"^\s*CREATE\s+(?:TEMP(?:ORARY)?\s+)?(?:UNLOGGED\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?({_IDENT})",
                     re.I | re.S)

PENDING_DDL = ("CREATE TABLE IF NOT EXISTS kacrm_pending_fk (tbl text COLLATE \"C\" NOT NULL,"
               " ref text COLLATE \"C\" NOT NULL, ddl text NOT NULL)")


def _bare(name: str) -> str:
    return name[1:-1].replace('""', '"') if name.startswith('"') else name.lower()


def created_table(sql: str) -> Optional[str]:
    m = _CREATE.match(sql)
    return _bare(m.group(1)) if m else None


def split_missing(raw: Any, sql: str) -> tuple[str, list[tuple[str, str]]]:
    """``sql`` without the foreign keys whose table does not exist, and those as (ref, ``ADD ...``) clauses.
    A column-level reference is dropped without waiting (its column name is not recoverable here)."""
    def missing(name: str) -> bool:
        return raw.execute("SELECT to_regclass(%s) IS NULL", (name,)).fetchone()[0]

    pending: list[tuple[str, str]] = []

    def table_fk(m: re.Match) -> str:
        ref = _bare(m.group(1))
        if not missing(f'"{ref}"'):
            return m.group(0)
        pending.append((ref, "ADD " + m.group(0).lstrip(", \n\t")))
        return ""

    def column_fk(m: re.Match) -> str:
        ref = _bare(m.group(1))
        return "" if missing(f'"{ref}"') else m.group(0)

    out = _TABLE_FK.sub(table_fk, sql)
    out = _COLUMN_FK.sub(column_fk, out)
    return out, pending


def remember(run: Callable[[str, Any], Any], table: str, pending: list[tuple[str, str]]) -> None:
    run(PENDING_DDL, ())
    for ref, ddl in pending:
        run("INSERT INTO kacrm_pending_fk (tbl, ref, ddl) VALUES (%s, %s, %s)", (table, ref, ddl))


def apply_pending(raw: Any, run: Callable[[str, Any], Any], table: str) -> None:
    """Add the constraints that waited for ``table``; one existing rows violate is dropped (SQLite never
    checked them either)."""
    if raw.execute("SELECT to_regclass('kacrm_pending_fk') IS NULL").fetchone()[0]:
        return
    rows = raw.execute("SELECT tbl, ddl FROM kacrm_pending_fk WHERE ref = %s", (table,)).fetchall()
    for tbl, ddl in rows:
        try:
            run(f'ALTER TABLE "{tbl}" {ddl}', ())
        except Exception as exc:  # noqa: BLE001 - a violating constraint stays unenforced, as in SQLite
            logger.warning("kacrm: could not add deferred foreign key on %s: %s", tbl, exc)
    if rows:
        run("DELETE FROM kacrm_pending_fk WHERE ref = %s", (table,))
