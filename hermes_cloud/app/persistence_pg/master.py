"""``sqlite_master`` for a postgres-backed KaCRM state store.

Upstream reads ``sqlite_master`` to learn whether a table / index / trigger exists and, in places, compares a
table's stored ``CREATE`` text against the DDL it expects (legacy-layout migrations). Each profile schema keeps
``kacrm_sqlite_master``: one row per object with the original SQLite DDL, written when the reference schema is
applied and whenever the facade runs a ``CREATE`` / ``DROP`` / ``ALTER``. Views ``sqlite_master`` and
``sqlite_schema`` read it with SQLite's column names.
"""

from __future__ import annotations

import re
from typing import Any, Optional

MASTER_DDL = (
    "CREATE TABLE IF NOT EXISTS kacrm_sqlite_master ("
    " seq bigserial, type text COLLATE \"C\" NOT NULL, name text COLLATE \"C\" NOT NULL PRIMARY KEY,"
    " tbl_name text COLLATE \"C\" NOT NULL, sql text COLLATE \"C\")",
    "CREATE OR REPLACE VIEW sqlite_master AS SELECT type, name, tbl_name,"
    " CASE WHEN type IN ('table', 'index') THEN 1 ELSE 0 END AS rootpage, sql, seq AS rowid"
    " FROM kacrm_sqlite_master",
    "CREATE OR REPLACE VIEW sqlite_schema AS SELECT * FROM sqlite_master",
)

_IDENT = r'(?:"(?:[^"]|"")+"|`[^`]+`|\[[^\]]+\]|[A-Za-z_][\w$]*)'
_NAME = rf"(?:{_IDENT}\s*\.\s*)?({_IDENT})"
_CREATE = re.compile(
    rf"^\s*CREATE\s+(?:TEMP(?:ORARY)?\s+)?(?:UNIQUE\s+)?(TABLE|INDEX|TRIGGER|VIEW)\s+(?:IF\s+NOT\s+EXISTS\s+)?{_NAME}",
    re.I | re.S)
_INDEX_ON = re.compile(rf"\bON\s+{_NAME}", re.I | re.S)
_TRIGGER_ON = re.compile(rf"\b(?:INSERT|DELETE|UPDATE(?:\s+OF\s+.+?)?)\s+ON\s+{_NAME}", re.I | re.S)
_DROP = re.compile(rf"^\s*DROP\s+(TABLE|INDEX|TRIGGER|VIEW)\s+(?:IF\s+EXISTS\s+)?{_NAME}", re.I | re.S)
_RENAME = re.compile(rf"^\s*ALTER\s+TABLE\s+{_NAME}\s+RENAME\s+TO\s+{_NAME}\s*;?\s*$", re.I | re.S)
_RENAME_COLUMN = re.compile(rf"^\s*ALTER\s+TABLE\s+{_NAME}\s+RENAME\s+(?:COLUMN\s+)?{_NAME}\s+TO\s+{_NAME}", re.I | re.S)
_ADD_COLUMN = re.compile(rf"^\s*ALTER\s+TABLE\s+{_NAME}\s+ADD\s+(?:COLUMN\s+)?(.+?)\s*;?\s*$", re.I | re.S)
_DROP_COLUMN = re.compile(rf"^\s*ALTER\s+TABLE\s+{_NAME}\s+DROP\s+(?:COLUMN\s+)?{_NAME}", re.I | re.S)


def _bare(name: str) -> str:
    if name[:1] in "\"`[":
        name = name[1:-1].replace('""', '"')
    return name


def _stored_sql(sql: str) -> str:
    """SQLite stores the statement as written, minus ``IF NOT EXISTS``, a trailing ``;`` and outer whitespace."""
    text = sql.strip().rstrip(";").rstrip()
    return re.sub(r"(?i)\bIF\s+NOT\s+EXISTS\s+", "", text, count=1)


def master_row(sql: str) -> Optional[tuple[str, str, str, str]]:
    """``(type, name, tbl_name, sql)`` for a ``CREATE`` statement; None for anything else."""
    m = _CREATE.match(sql)
    if not m:
        return None
    kind, name = m.group(1).lower(), _bare(m.group(2))
    tbl = name
    rest = sql[m.end():]
    if kind == "index":
        on = _INDEX_ON.search(rest)
        tbl = _bare(on.group(1)) if on else name
    elif kind == "trigger":
        on = _TRIGGER_ON.search(rest)
        tbl = _bare(on.group(1)) if on else name
    return kind, name, tbl, _stored_sql(sql)


def seed_rows(raw: Any, objects) -> None:
    """Record the reference schema's objects (``(type, name, tbl_name, sql)`` from upstream's own store)."""
    for kind, name, tbl, sql in objects:
        if sql is None:
            continue
        raw.execute(
            "INSERT INTO kacrm_sqlite_master(type, name, tbl_name, sql) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (name) DO NOTHING", (kind, name, tbl, sql))


def record(raw: Any, sql: str) -> None:
    """Keep ``kacrm_sqlite_master`` in step with one DDL statement that just ran."""
    row = master_row(sql)
    if row is not None:
        raw.execute(
            "INSERT INTO kacrm_sqlite_master(type, name, tbl_name, sql) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (name) DO NOTHING", row)
        return
    m = _DROP.match(sql)
    if m:
        kind, name = m.group(1).lower(), _bare(m.group(2))
        if kind == "table":
            raw.execute("DELETE FROM kacrm_sqlite_master WHERE lower(tbl_name) = lower(%s)", (name,))
        raw.execute("DELETE FROM kacrm_sqlite_master WHERE lower(name) = lower(%s)", (name,))
        return
    m = _RENAME.match(sql)
    if m:
        old, new = _bare(m.group(1)), _bare(m.group(2))
        raw.execute(
            "UPDATE kacrm_sqlite_master SET sql = regexp_replace(sql, %s, %s, 'i') "
            "WHERE type = 'table' AND lower(name) = lower(%s)",
            (r"^(CREATE\s+TABLE\s+)(" + _IDENT + r")", r"\1" + _quote_like(new), old))
        raw.execute(
            "UPDATE kacrm_sqlite_master SET name = CASE WHEN lower(name) = lower(%s) THEN %s ELSE name END, "
            "tbl_name = %s WHERE lower(tbl_name) = lower(%s)", (old, new, new, old))
        return
    m = _ADD_COLUMN.match(sql)
    if m and not _RENAME_COLUMN.match(sql):
        table, coldef = _bare(m.group(1)), m.group(2).strip()
        raw.execute(
            "UPDATE kacrm_sqlite_master SET sql = regexp_replace(sql, '\\s*\\)\\s*$', '') || ', ' || %s || ')' "
            "WHERE type = 'table' AND lower(name) = lower(%s)", (coldef, table))


def _quote_like(name: str) -> str:
    return name if re.fullmatch(r"[A-Za-z_][\w$]*", name) else '"' + name.replace('"', '""') + '"'
