"""The ``sqlite_compat`` SQL functions behave as their SQLite namesakes."""

from __future__ import annotations

import pytest


def _one(raw, sql: str, params=()):
    return raw.execute(sql, params).fetchone()[0]


@pytest.mark.parametrize("value, text", [
    (1e20, "1.0e+20"), (5e-324, "4.94065645841247e-324"), (2.2250738585072014e-308, "2.2250738585072e-308"), (1e-7, "1.0e-07"), (-0.0, "0.0"), (1.25, "1.25"), (100.0, "100.0"),
    (1.2345678901234567, "1.23456789012346"), (float("inf"), "Inf"), (float("-inf"), "-Inf"), (5, "5"), ("x", "x"),
])
def test_as_text_renders_reals_like_sqlite(pg, value, text):
    raw, _ = pg
    assert _one(raw, "SELECT sqlite_compat.as_text(%s)", (value,)) == text


def test_json_functions(pg):
    raw, _ = pg
    doc = '{"b": [1, 2], "a": {"x": "y"}, "t": true}'
    assert _one(raw, "SELECT sqlite_compat.json(%s)", (doc,)) == '{"b":[1,2],"a":{"x":"y"},"t":true}'
    assert _one(raw, "SELECT json_extract(%s, '$.a.x')", (doc,)) == "y"
    assert _one(raw, "SELECT json_extract(%s, '$.b[#-1]')", (doc,)) == "2"
    assert _one(raw, "SELECT json_extract_num(%s, '$.t')", (doc,)) == 1
    assert _one(raw, "SELECT json_type(%s, '$.b')", (doc,)) == "array"
    assert _one(raw, "SELECT json_mutate('[1]', 'insert', jv('$[#]'), jv(2))") == "[1,2]"
    assert _one(raw, "SELECT json_valid('{')") == 0


def test_string_functions(pg):
    raw, _ = pg
    assert _one(raw, "SELECT sqlite_compat.substr('abcdef', -2)") == "ef"
    assert _one(raw, "SELECT sqlite_compat.substr('abcdef', 2, 3)") == "bcd"
    assert _one(raw, "SELECT instr('hello', 'll')") == 3
    assert _one(raw, "SELECT 'abc' ~# 'a*'") == 1
    assert _one(raw, "SELECT 'Abc' ~# 'a*'") == 0
    assert _one(raw, "SELECT sqlite_compat.chr(0)") == "\x00"  # stored as U+FFFF, read back as NUL


def test_limits_aggregates_and_mixed_comparisons(pg):
    raw, _ = pg
    assert _one(raw, "SELECT sqlite_compat.lim(-1)") is None
    assert _one(raw, "SELECT sqlite_compat.off(-5)") == 0
    assert _one(raw, "SELECT sum(x > 1) FROM (VALUES (1), (2), (3)) v(x)") == 2
    assert _one(raw, "SELECT 5 = '5'::text") == 1
    assert _one(raw, "SELECT 5 IN (SELECT value FROM json_each('[4, 5]'))") == 1


def test_date_functions(pg):
    raw, _ = pg
    assert _one(raw, "SELECT sqlite_compat.datetime(0, 'unixepoch')") == "1970-01-01 00:00:00"
    assert _one(raw, "SELECT sqlite_compat.date('2026-03-04 05:06:07')") == "2026-03-04"
    assert _one(raw, "SELECT sqlite_compat.strftime('%%Y', '2026-03-04')") == "2026"
