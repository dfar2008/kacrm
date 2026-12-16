"""SQLite -> PostgreSQL statement translation (no database needed)."""

from __future__ import annotations

import pytest

from hermes_cloud.app.persistence_pg.sqltranslate import Catalog, split_statements, translate


@pytest.fixture
def catalog() -> Catalog:
    cat = Catalog()
    translate("CREATE TABLE m (id INTEGER PRIMARY KEY, content TEXT, ts REAL, grant TEXT, kind TEXT)", cat)
    translate("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT, n INTEGER DEFAULT 0)", cat)
    return cat


def _sql(sql: str, catalog: Catalog) -> str:
    return " ".join(translate(sql, catalog).text.split())


def test_create_table_maps_types_collation_and_rowid_alias(catalog):
    tr = translate("CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY, name TEXT NOT NULL, grant TEXT, "
                   "PRIMARY KEY (id, grant))", Catalog())
    text = " ".join(s.text for s in (tr.statements or (tr,)))
    assert 'name text COLLATE "C" NOT NULL' in text
    assert '"grant" text COLLATE "C"' in text and 'PRIMARY KEY (id, "grant")' in text


def test_parameters_and_percent_escaping(catalog):
    tr = translate("SELECT * FROM kv WHERE key LIKE '%x%' AND value = ?2 AND n = ?1", catalog)
    assert "%%x%%" in tr.text and tr.param_order == (1, 0)
    named = translate("SELECT * FROM kv WHERE key = :k", catalog)
    assert "%(k)s" in named.text and named.named


def test_insert_or_ignore_and_replace(catalog):
    assert "ON CONFLICT DO NOTHING" in _sql("INSERT OR IGNORE INTO kv (key, value) VALUES (?, ?)", catalog)
    replaced = _sql("INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)", catalog)
    assert "ON CONFLICT (key) DO UPDATE SET" in replaced and "n = DEFAULT" in replaced


def test_insert_into_integer_pk_returns_the_rowid(catalog):
    tr = translate("INSERT INTO m (content) VALUES (?)", catalog)
    assert tr.returns_rowid and tr.text.rstrip().endswith("RETURNING id")


def test_text_affinity_wraps_parameters_bound_to_text_columns(catalog):
    assert "VALUES (sqlite_compat.as_text(%s), %s)" in _sql("INSERT INTO m (content, ts) VALUES (?, ?)", catalog)
    assert "SET content = sqlite_compat.as_text(%s), ts = %s" in _sql(
        "UPDATE m SET content = ?, ts = ? WHERE id = ?", catalog)


def test_reserved_column_names_are_quoted(catalog):
    assert 'SELECT "grant" FROM m WHERE "grant" = %s ORDER BY id' == _sql("SELECT grant FROM m WHERE grant = ?", catalog)


def test_null_ordering_matches_sqlite(catalog):
    text = _sql("SELECT id FROM m ORDER BY ts DESC, content", catalog)
    assert "ts DESC NULLS LAST" in text and "content NULLS FIRST" in text


def test_limit_offset_and_empty_in(catalog):
    text = _sql("SELECT id FROM m WHERE kind IN () LIMIT ? OFFSET ?", catalog)
    assert "IN (SELECT NULL WHERE false)" in text
    assert "LIMIT sqlite_compat.lim( %s)" in text and "OFFSET sqlite_compat.off( %s)" in text
    assert "LIMIT ALL" in _sql("SELECT id FROM m LIMIT -1", catalog)


def test_recursive_cte_collates_the_anchor_and_drops_a_limit_it_cannot_bound(catalog):
    tr = translate("WITH RECURSIVE c(x) AS (SELECT ? UNION SELECT x FROM c LIMIT ?) SELECT * FROM c WHERE x = ?",
                   catalog)
    assert '%s::text COLLATE "C"' in tr.text and "c__kacrm_lim" in tr.text
    tr = translate("WITH RECURSIVE c(x) AS (SELECT ? UNION SELECT x FROM c LIMIT ? OFFSET 1) SELECT * FROM c WHERE x = ?",
                   catalog)
    assert "LIMIT" not in tr.text and tr.param_order == (0, 2)


def test_boolean_contexts(catalog):
    assert "WHERE truthy(n) AND truthy(json_extract(value, '$.x'))" in _sql(
        "SELECT 1 FROM kv WHERE n AND json_extract(value, '$.x')", catalog)
    assert "ELSE false END" in _sql("SELECT CASE WHEN n > 1 THEN value IS NULL ELSE 0 END FROM kv", catalog)
    assert "json_extract_num(value, '$.n') > 3" in _sql("SELECT 1 FROM kv WHERE json_extract(value, '$.n') > 3",
                                                         catalog)


def test_sqlite_operators_and_functions(catalog):
    text = _sql("SELECT ifnull(a, 1), max(a, b), substr(a, -2), a GLOB 'x*', a IS b, char(0, 65), json(a) "
                "FROM kv WHERE a LIKE ?", catalog)
    for piece in ("coalesce(a, 1)", "GREATEST(a, b)", "sqlite_compat.substr(a, -2)", "a ~# 'x*'",
                  "a IS NOT DISTINCT FROM b", "sqlite_compat.chr(0)", "sqlite_compat.json(a)", "sqlite_compat.like(a , %s)"):
        assert piece in text, piece


def test_transaction_control_and_savepoints(catalog):
    assert translate("BEGIN IMMEDIATE", catalog).kind == "begin"
    assert translate("COMMIT", catalog).kind == "commit"
    sp = translate("ROLLBACK TO SAVEPOINT work", catalog)
    assert (sp.kind, sp.text, sp.pragma) == ("savepoint", "work", ("ROLLBACK",))
    assert translate("RELEASE work", catalog).pragma == ("RELEASE",)
    assert translate("PRAGMA table_info(m)", catalog).kind == "pragma"


def test_split_statements_keeps_trigger_bodies_whole():
    script = ("CREATE TABLE a (x); CREATE TRIGGER t AFTER INSERT ON a BEGIN UPDATE a SET x = 1; "
              "DELETE FROM a WHERE x = 2; END; SELECT 1;")
    parts = split_statements(script)
    assert len(parts) == 3 and parts[1].strip().startswith("CREATE TRIGGER") and parts[1].rstrip().rstrip(";").endswith("END")


def test_recursive_limit_becomes_a_breadth_first_bound():
    text = _sql("WITH RECURSIVE w(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM w LIMIT ?) SELECT n FROM w", Catalog())
    assert "w__kacrm_all(n, kacrm_d) AS (SELECT 1, 0 UNION ALL SELECT n + 1, w__kacrm_all.kacrm_d + 1" in text
    assert "w__kacrm_lim(kacrm_n) AS (SELECT sqlite_compat.lim(%s))" in text
    assert text.endswith("w(n) AS (SELECT n FROM w__kacrm_all ORDER BY kacrm_d LIMIT (SELECT kacrm_n FROM w__kacrm_lim)) SELECT n FROM w")
