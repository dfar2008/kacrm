"""``PgConnection`` behaves like the ``sqlite3.Connection`` the SQLite repositories were written against."""

from __future__ import annotations

import sqlite3

import pytest


@pytest.fixture
def conn(pg):
    from hermes_cloud.app.persistence_pg.facade import PgConnection
    from hermes_cloud.app.persistence_pg.master import MASTER_DDL
    from hermes_cloud.app.persistence_pg.schema import lock_key_for
    from hermes_cloud.app.persistence_pg.sqltranslate import Catalog

    raw, schema = pg
    for ddl in MASTER_DDL:
        raw.execute(ddl)
    c = PgConnection(raw, schema=schema, lock_key=lock_key_for(schema), catalog=Catalog())
    c.row_factory = sqlite3.Row
    c.executescript("""
        CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT NOT NULL, score REAL, tag TEXT UNIQUE);
        CREATE TABLE refs (note_id INTEGER NOT NULL, FOREIGN KEY (note_id) REFERENCES notes(id) ON DELETE CASCADE);
        CREATE INDEX idx_notes_tag ON notes(tag);
    """)
    return c


def test_rows_lastrowid_and_rowcount(conn):
    cur = conn.execute("INSERT INTO notes (body, score) VALUES (?, ?)", ("a", 1.5))
    assert cur.lastrowid == 1
    conn.execute("INSERT INTO notes (body) VALUES (?)", ("b",))
    row = conn.execute("SELECT id, body, score FROM notes WHERE id = ?", (1,)).fetchone()
    assert isinstance(row, sqlite3.Row) and row["body"] == "a" and row["score"] == 1.5
    assert conn.execute("UPDATE notes SET body = 'c'").rowcount == 2


def test_nul_bytes_round_trip_through_text(conn):
    conn.execute("INSERT INTO notes (body) VALUES (?)", ("\x00json:[1]",))
    assert conn.execute("SELECT body FROM notes").fetchone()[0] == "\x00json:[1]"
    assert conn.execute("SELECT count(*) FROM notes WHERE substr(body, 1, 6) = char(0) || 'json:'").fetchone()[0] == 1


def test_errors_map_to_sqlite3(conn):
    conn.execute("INSERT INTO notes (body, tag) VALUES ('a', 't')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO notes (body, tag) VALUES ('b', 't')")
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        conn.execute("SELECT * FROM missing")


def test_statement_failure_inside_a_transaction_keeps_the_transaction(conn):
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT INTO notes (body, tag) VALUES ('a', 't')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO notes (body, tag) VALUES ('b', 't')")
    conn.execute("INSERT INTO notes (body, tag) VALUES ('c', 'u')")
    conn.commit()
    assert [r[0] for r in conn.execute("SELECT body FROM notes ORDER BY id")] == ["a", "c"]


def test_savepoints_follow_sqlite(conn):
    conn.execute("SAVEPOINT outer_sp")  # opens a transaction
    assert conn.in_transaction
    conn.execute("INSERT INTO notes (body) VALUES ('kept')")
    conn.execute("SAVEPOINT inner_sp")
    conn.execute("INSERT INTO notes (body) VALUES ('undone')")
    conn.execute("ROLLBACK TO inner_sp")
    conn.execute("RELEASE inner_sp")
    conn.execute("RELEASE outer_sp")  # releasing the outermost commits
    assert not conn.in_transaction
    assert [r[0] for r in conn.execute("SELECT body FROM notes")] == ["kept"]


def test_pragmas_and_sqlite_master(conn):
    info = [tuple(r) for r in conn.execute("PRAGMA table_info(notes)")]
    assert [(r[1], r[5]) for r in info] == [("id", 1), ("body", 0), ("score", 0), ("tag", 0)]
    fks = [tuple(r) for r in conn.execute("PRAGMA foreign_key_list(refs)")]
    assert [(r[2], r[3], r[4], r[6]) for r in fks] == [("notes", "note_id", "id", "CASCADE")]
    names = {(r[0], r[1]) for r in conn.execute("SELECT type, name FROM sqlite_master")}
    assert {("table", "notes"), ("table", "refs"), ("index", "idx_notes_tag")} <= names
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'notes'").fetchone()[0]
    assert sql.startswith("CREATE TABLE notes")
    conn.execute("ALTER TABLE notes ADD COLUMN extra TEXT")
    assert conn.execute("SELECT sql FROM sqlite_master WHERE name = 'notes'").fetchone()[0].endswith(", extra TEXT)")
    conn.execute("DROP TABLE refs")
    assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'refs'").fetchone() is None


def test_vacuum_into_writes_a_sqlite_snapshot(conn, tmp_path):
    conn.execute("INSERT INTO notes (body, score, tag) VALUES (?, ?, ?)", ("a\x00b", 1.5, "t"))
    conn.execute("INSERT INTO notes (body) VALUES ('plain')")
    target = tmp_path / "snap.db"
    conn.execute("VACUUM INTO ?", (str(target),))
    with sqlite3.connect(target) as snap:
        assert snap.execute("SELECT body, score, tag FROM notes ORDER BY id").fetchall() == [
            ("a\x00b", 1.5, "t"), ("plain", None, None)]
        assert snap.execute("SELECT 1 FROM sqlite_master WHERE name = 'idx_notes_tag'").fetchone() == (1,)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("VACUUM INTO ?", (str(target),))  # SQLite refuses an existing file


def test_sqlite_string_semantics(conn):
    # length / LIKE read up to the first NUL; LIKE folds ASCII only and has no default escape
    row = conn.execute("SELECT length(?), ? LIKE 'a%', ? LIKE '%b%'", ("a\x00b", "a\x00b", "a\x00b")).fetchone()
    assert tuple(row) == (1, 1, 0)
    row = conn.execute("SELECT 'ÄRGER' LIKE 'ärger', 'ABC' LIKE 'abc', 'a\\b' LIKE 'a\\b'").fetchone()
    assert tuple(row) == (0, 1, 1)
    assert tuple(conn.execute("SELECT lower('ÄB'), upper('äb')").fetchone()) == ("Äb", "äB")


def test_progress_handler_interrupts(conn):
    import time

    conn.set_progress_handler(lambda: 1, 1000)
    with pytest.raises(sqlite3.OperationalError, match="interrupt"):
        conn.execute("SELECT 1")
    deadline = time.monotonic() + 0.2
    conn.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
    started = time.monotonic()
    with pytest.raises(sqlite3.OperationalError, match="interrupt"):
        conn.execute("SELECT pg_sleep(5)")
    assert time.monotonic() - started < 2
    conn.set_progress_handler(None, 0)
    assert tuple(conn.execute("SELECT 1").fetchone()) == (1,)
