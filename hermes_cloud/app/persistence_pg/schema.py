"""Profile schemas for the postgres store, derived from upstream's own SQLite schema.

Upstream owns the state schema (``persistence/sqlite/_schema*.py``: ``SCHEMA_SQL`` plus the reconcile and heal
steps run at open). Rather than re-declare it, ``reference_schema()`` opens a throwaway SQLite store with
upstream's own holder, reads back the resulting ``sqlite_master`` and seed rows, and translates every table,
index, view and trigger to postgres (``sqltranslate``). An upgrade of Hermes therefore changes the postgres
schema exactly as it changes a SQLite one: ``ensure_profile_schema`` applies what is missing (tables, columns,
indexes, views, triggers) to an existing profile schema, keyed by a fingerprint of the reference.

Full-text search objects (``messages_fts*``) are left out: the postgres store reports FTS unavailable and
upstream's search falls back to its LIKE scan.

Each profile store is one postgres schema (``schema_name_for``) holding upstream's tables plus
``kacrm_store_meta`` (schema cookie, fingerprint, ``PRAGMA user_version``).
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import uuid
import datetime as _dt
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .master import MASTER_DDL, seed_rows as seed_master
from .sqltranslate import Catalog, Translation, translate

logger = logging.getLogger("kacrm.persistence_pg")

__all__ = ["ReferenceSchema", "reference_schema", "ensure_profile_schema", "schema_name_for", "lock_key_for"]

# Seed rows a fresh upstream store writes, regenerated per postgres store.
_FRESH_META_KEYS = {"store_instance_id", "store_created_at_utc"}
# Meta rows that describe a SQLite file and mean nothing for postgres.
_FILE_META_KEYS = {"db_file_generation", "fts_storage_version"}


@dataclass
class ReferenceSchema:
    objects: list[tuple[str, str, str, str]]          # (type, name, tbl_name, sqlite sql) in creation order
    seed: dict[str, tuple[tuple[str, ...], list[tuple]]]  # table -> (columns, rows)
    catalog: Catalog
    statements: dict[str, list[Translation]]          # object name -> translated statements
    columns: dict[str, list[tuple[str, str]]]         # table -> [(column, postgres column definition)]
    fingerprint: str = ""


_reference: Optional[ReferenceSchema] = None
_reference_lock = threading.Lock()


def _is_fts_object(name: str, sql: str) -> bool:
    lowered = name.lower()
    if lowered.startswith("messages_fts"):
        return True
    return "messages_fts" in (sql or "").lower() and not lowered.startswith("idx_")


def _build_reference_sqlite(workdir: Path) -> tuple[list[tuple[str, str, str, str]], dict]:
    """Open a SQLite store with upstream's holder in ``workdir`` and read back its schema and seed rows."""
    from persistence.sqlite._holder import StoreHolder

    db_path = workdir / "state.db"
    holder = StoreHolder(db_path, creation_site="kacrm.persistence_pg.reference")
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            objects = [tuple(r) for r in conn.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_master "
                "WHERE name NOT LIKE 'sqlite_%' AND sql IS NOT NULL ORDER BY rowid")]
            seed = {}
            for table in ("schema_version", "state_meta"):
                cur = conn.execute(f"SELECT * FROM {table}")
                cols = tuple(d[0] for d in cur.description)
                seed[table] = (cols, [tuple(r) for r in cur.fetchall()])
        finally:
            conn.close()
    finally:
        holder.close()
    return objects, seed


def reference_schema() -> ReferenceSchema:
    """Upstream's current state schema, translated to postgres (built once per process)."""
    global _reference
    with _reference_lock:
        if _reference is not None:
            return _reference
        from hermes_constants import get_hermes_home

        base = Path(get_hermes_home())
        base.mkdir(parents=True, exist_ok=True)
        workdir = Path(tempfile.mkdtemp(prefix=".kacrm-pg-reference-", dir=str(base)))
        try:
            objects, seed = _build_reference_sqlite(workdir)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
        objects = [o for o in objects if not _is_fts_object(o[1], o[3])]
        catalog = Catalog()
        statements: dict[str, list[Translation]] = {}
        # Tables first so the catalog knows every key before an index / trigger / view is translated.
        order = {"table": 0, "index": 1, "view": 2, "trigger": 3}
        for kind, name, _tbl, sql in sorted(objects, key=lambda o: order.get(o[0], 9)):
            text = _with_if_not_exists(kind, sql)
            tr = translate(text, catalog)
            statements[name] = list(tr.statements) if tr.kind == "script" else [tr]
        columns = {}
        for kind, name, _tbl, _sql in objects:
            if kind != "table":
                continue
            create = statements[name][0].text
            body = create[create.index("(") + 1:create.rindex(")")]
            columns[name.lower()] = _column_defs(body)
        fingerprint = hashlib.sha256(
            "\n".join(f"{k}:{n}:{s}" for k, n, _t, s in objects).encode()).hexdigest()[:24]
        catalog.version = int(fingerprint[:8], 16)
        _reference = ReferenceSchema(objects=objects, seed=seed, catalog=catalog, statements=statements,
                                     columns=columns, fingerprint=fingerprint)
        return _reference


def _with_if_not_exists(kind: str, sql: str) -> str:
    if kind == "table":
        return re.sub(r"^\s*CREATE\s+TABLE\s+(?!IF\s+NOT\s+EXISTS)", "CREATE TABLE IF NOT EXISTS ", sql, flags=re.I)
    if kind == "index":
        return re.sub(r"^\s*CREATE\s+(UNIQUE\s+)?INDEX\s+(?!IF\s+NOT\s+EXISTS)", r"CREATE \1INDEX IF NOT EXISTS ", sql, flags=re.I)
    if kind == "view":
        return re.sub(r"^\s*CREATE\s+VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?", "CREATE OR REPLACE VIEW ", sql, flags=re.I)
    if kind == "trigger":
        return re.sub(r"^\s*CREATE\s+TRIGGER\s+(?:IF\s+NOT\s+EXISTS\s+)?", "CREATE TRIGGER ", sql, flags=re.I)
    return sql


def _column_defs(body: str) -> list[tuple[str, str]]:
    """``[(name, definition)]`` of the column lines of a translated CREATE TABLE body (constraints skipped)."""
    parts, depth, cur = [], 0, []
    for ch in body:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(cur)); cur = []
            continue
        cur.append(ch)
    if cur:
        parts.append("".join(cur))
    out = []
    for part in parts:
        p = part.strip()
        head = p.split(None, 1)[0].upper() if p else ""
        if not p or head in ("CONSTRAINT", "PRIMARY", "UNIQUE", "CHECK", "FOREIGN"):
            continue
        name = p.split(None, 1)[0].strip('"')
        out.append((name, p))
    return out


# ── profile schemas ─────────────────────────────────────────────────────────────────────────────


def schema_name_for(home_key: str, profile_name: str = "") -> str:
    """The postgres schema of one profile store: readable, unique per Hermes home, at most 63 bytes."""
    slug = re.sub(r"[^a-z0-9]+", "_", (profile_name or "").lower()).strip("_")[:24] or "default"
    digest = hashlib.sha256(home_key.encode()).hexdigest()[:12]
    return f"kacrm_state_{slug}_{digest}"


def lock_key_for(schema: str) -> int:
    """The advisory-lock key of one profile store's write lock (a signed 64-bit integer)."""
    value = int.from_bytes(hashlib.sha256(("kacrm.write." + schema).encode()).digest()[:8], "big")
    return value - (1 << 64) if value >= (1 << 63) else value


_META_DDL = ("CREATE TABLE IF NOT EXISTS kacrm_store_meta (key text PRIMARY KEY, value text NOT NULL)")
# Bumped when KaCRM's own layout around the reference schema changes (catalog tables, collations), so stores
# made by an older build are brought up to date even though upstream's reference schema did not move.
_LAYOUT_VERSION = "4"


# KaCRM's own objects beside upstream's tables (never in ``kacrm_sqlite_master``, so upstream never sees them):
# ``kacrm_turn_meta`` holds the SPA's per-turn timing (``messages.set_turn_meta``), and every inserted transcript
# row is queued in ``public.kacrm_agent_message_outbox`` for the cloud's Interaction Log drainer
# (``hermes_cloud.app.agent_store.drain_outbox``). A connection that sets ``kacrm.skip_outbox`` to ``1`` (the
# legacy-table migration, whose rows the Interaction Log already holds) queues nothing.
_KACRM_PUBLIC_DDL = (
    "CREATE TABLE IF NOT EXISTS public.kacrm_agent_message_outbox (schema_name text NOT NULL, "
    "message_id bigint NOT NULL, session_id text NOT NULL, enqueued_at timestamptz NOT NULL DEFAULT now(), "
    "PRIMARY KEY (schema_name, message_id))",
    """CREATE OR REPLACE FUNCTION public.kacrm_agent_message_enqueue() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    IF coalesce(current_setting('kacrm.skip_outbox', true), '') = '1' THEN
        RETURN NULL;
    END IF;
    IF NEW.role IN ('user', 'assistant', 'tool', 'system') AND NEW.display_kind IS DISTINCT FROM 'hidden' THEN
        INSERT INTO public.kacrm_agent_message_outbox (schema_name, message_id, session_id)
        VALUES (TG_TABLE_SCHEMA, NEW.id, NEW.session_id) ON CONFLICT DO NOTHING;
    END IF;
    RETURN NULL;
END
$fn$""",
)
_KACRM_SCHEMA_DDL = (
    # No foreign key to ``messages``: upstream may rebuild that table, and a dependent constraint would refuse it.
    "CREATE TABLE IF NOT EXISTS kacrm_turn_meta (message_id bigint PRIMARY KEY, "
    "session_id text NOT NULL, turn_meta jsonb NOT NULL, "
    "recorded_at timestamptz NOT NULL DEFAULT now())",
    "CREATE INDEX IF NOT EXISTS kacrm_turn_meta_session ON kacrm_turn_meta (session_id)",
    "DROP TRIGGER IF EXISTS kacrm_agent_message_outbox ON messages",
    "CREATE TRIGGER kacrm_agent_message_outbox AFTER INSERT ON messages FOR EACH ROW "
    "EXECUTE FUNCTION public.kacrm_agent_message_enqueue()",
)


def _has_outbox_trigger(raw) -> bool:
    """Whether ``messages`` still carries the outbox trigger: a table rebuild by upstream drops it."""
    return raw.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'kacrm_agent_message_outbox' "
        "AND tgrelid = to_regclass('messages'))").fetchone()[0]


def _apply_kacrm_objects(raw) -> None:
    """Create KaCRM's objects in the schema ``search_path`` names first (after upstream's ``messages``). The
    shared function is replaced under one lock: two profiles bootstrapping at once would otherwise collide."""
    raw.execute("SELECT pg_advisory_xact_lock(hashtext('kacrm.schema.public'))")
    for ddl in _KACRM_PUBLIC_DDL + _KACRM_SCHEMA_DDL:
        raw.execute(ddl)


def _run_translated(raw, tr: Translation) -> None:
    if tr.kind == "script":
        for sub in tr.statements:
            _run_translated(raw, sub)
        return
    if tr.kind != "sql":
        return
    raw.execute(tr.text.replace("%%", "%"))


def ensure_profile_schema(raw, schema: str, *, home_key: str, profile_path: str) -> bool:
    """Create or bring up to date one profile's schema on ``raw`` (an autocommit psycopg connection).

    Serialized across processes by an advisory lock; a schema whose stored fingerprint matches the reference
    is left untouched. Returns True when the schema was created."""
    ref = reference_schema()
    with raw.transaction():
        raw.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("kacrm.schema." + schema,))
        exists = raw.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", (schema,)).fetchone() is not None
        if exists:
            raw.execute(f'SET LOCAL search_path TO "{schema}", sqlite_compat, public')
            has_meta = raw.execute("SELECT to_regclass('kacrm_store_meta') IS NOT NULL").fetchone()[0]
            if has_meta:
                row = raw.execute("SELECT value FROM kacrm_store_meta WHERE key = 'fingerprint'").fetchone()
                if row is not None and row[0] == f"{ref.fingerprint}:{_LAYOUT_VERSION}" and _has_outbox_trigger(raw):
                    return False
        raw.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
        raw.execute(f'SET LOCAL search_path TO "{schema}", sqlite_compat, public')
        raw.execute(_META_DDL)
        for ddl in MASTER_DDL:
            raw.execute(ddl)
        _apply_reference(raw, ref)
        _apply_kacrm_objects(raw)
        seed_master(raw, ref.objects)
        if not exists:
            _seed(raw, ref)
        raw.execute(
            "INSERT INTO kacrm_store_meta(key, value) VALUES ('fingerprint', %s), ('home_key', %s), ('profile_path', %s) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (f"{ref.fingerprint}:{_LAYOUT_VERSION}", home_key, profile_path))
        # The store's identity across processes, in place of a database file's (st_dev, st_ino): a dropped and
        # recreated schema is a new store to every per-process "set up once" cache.
        raw.execute("INSERT INTO kacrm_store_meta(key, value) VALUES ('instance', %s) ON CONFLICT (key) DO NOTHING",
                    (str(uuid.uuid4().int >> 66),))
        raw.execute(
            "INSERT INTO kacrm_store_meta(key, value) VALUES ('schema_cookie', '1') "
            "ON CONFLICT (key) DO UPDATE SET value = (kacrm_store_meta.value::bigint + 1)::text")
        raw.execute(
            "CREATE TABLE IF NOT EXISTS public.kacrm_state_stores (schema_name text PRIMARY KEY, home_key text NOT NULL, "
            "profile_path text NOT NULL, created_at timestamptz NOT NULL DEFAULT now())")
        raw.execute(
            "INSERT INTO public.kacrm_state_stores(schema_name, home_key, profile_path) VALUES (%s, %s, %s) "
            "ON CONFLICT (schema_name) DO UPDATE SET home_key = EXCLUDED.home_key, profile_path = EXCLUDED.profile_path",
            (schema, home_key, profile_path))
    return not exists


def _apply_reference(raw, ref: ReferenceSchema) -> None:
    """Every reference object, idempotently: tables (then any missing columns), indexes, views, triggers."""
    live_cols: dict[str, set[str]] = {}
    for table, col in raw.execute(
            "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = current_schema()"):
        live_cols.setdefault(table, set()).add(col)
    live_triggers = {r[0] for r in raw.execute(
        "SELECT t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
        "WHERE NOT t.tgisinternal AND c.relnamespace = current_schema()::regnamespace")}
    order = {"table": 0, "index": 1, "view": 2, "trigger": 3}
    for kind, name, _tbl, _sql in sorted(ref.objects, key=lambda o: order.get(o[0], 9)):
        stmts = ref.statements[name]
        if kind == "table" and name.lower() in live_cols:
            have = live_cols[name.lower()]
            for col, definition in ref.columns.get(name.lower(), []):
                if col.lower() not in have:
                    # ADD COLUMN cannot carry PRIMARY KEY / UNIQUE onto a populated table; keep the type + default.
                    clean = re.sub(r"\bPRIMARY\s+KEY\b|\bUNIQUE\b", "", definition, flags=re.I)
                    raw.execute(f'ALTER TABLE "{name.lower()}" ADD COLUMN IF NOT EXISTS {clean}'.replace("%%", "%"))
            for extra in stmts[1:]:  # rowid-alias trigger
                _run_translated(raw, extra)
            continue
        if kind == "trigger":
            if name in live_triggers:
                trg_table = _tbl.lower()
                raw.execute(f'DROP TRIGGER IF EXISTS "{name}" ON "{trg_table}"')
            for tr in stmts:
                _run_translated(raw, tr)
            continue
        for tr in stmts:
            _run_translated(raw, tr)


def _seed(raw, ref: ReferenceSchema) -> None:
    for table, (cols, rows) in ref.seed.items():
        for row in rows:
            values = dict(zip(cols, row))
            if table == "state_meta":
                key = values.get("key")
                if key in _FILE_META_KEYS:
                    continue
                if key == "store_instance_id":
                    values["value"] = str(uuid.uuid4())
                elif key == "store_created_at_utc":
                    values["value"] = _dt.datetime.now(_dt.timezone.utc).isoformat()
            names = ", ".join(f'"{c}"' for c in values)
            marks = ", ".join(["%s"] * len(values))
            raw.execute(f'INSERT INTO "{table}" ({names}) VALUES ({marks}) ON CONFLICT DO NOTHING',
                        [str(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and table == "state_meta" else v
                         for v in values.values()])
