"""SQLite-compatible functions and operators for postgres (the ``sqlite_compat`` schema).

Installed once per database (``ensure_compat``); every backend connection keeps ``sqlite_compat``
on its ``search_path`` so upstream SQL calling ``json_extract`` / ``json_each`` / ``instr`` /
``iif`` / ``group_concat`` ... runs unchanged after ``sqltranslate``. Written for PostgreSQL 15+
(the KaCRM container ships 15; compose uses 16).

SQLite semantics kept where upstream relies on them:

* ``json_extract`` returns SQL text for scalars (JSON ``true``/``false`` → ``1``/``0``, as SQLite)
  and the JSON text for objects/arrays; a malformed document raises, as SQLite does.
* ``json_valid`` returns boolean (it is used as a condition); ``=``/``<>`` between boolean and
  integer are defined so ``json_valid(x) = 1`` also works.
* ``json_set`` / ``json_insert`` / ``json_replace`` / ``json_patch`` / ``json_remove`` take JSON
  text and return JSON text; ``sqltranslate`` wraps their value arguments in ``jv(...)``.
* ``GLOB`` is the ``~#`` operator (``!~#`` for ``NOT GLOB``), case-sensitive, ``*``/``?``/``[...]``.
"""

from __future__ import annotations

import threading

COMPAT_VERSION = 14

COMPAT_SQL = r"""
CREATE SCHEMA IF NOT EXISTS sqlite_compat;
SET LOCAL search_path TO sqlite_compat, public;

CREATE TABLE IF NOT EXISTS sqlite_compat.compat_version (version integer NOT NULL);

-- ── JSON ──────────────────────────────────────────────────────────────────────────────────────
CREATE OR REPLACE FUNCTION sqlite_compat.json_path(p text) RETURNS text[] LANGUAGE plpgsql IMMUTABLE STRICT AS $f$
DECLARE out text[] := '{}'; rest text; m text[];
BEGIN
  IF p = '$' THEN RETURN out; END IF;
  IF left(p, 1) <> '$' THEN RAISE EXCEPTION 'JSON path error near ''%''', p; END IF;
  rest := substr(p, 2);
  WHILE rest <> '' LOOP
    IF left(rest, 2) = '."' THEN
      m := regexp_match(rest, '^\."((?:[^"]|"")*)"');
      out := out || replace(m[1], '""', '"'); rest := substr(rest, length(m[1]) + 4);
    ELSIF left(rest, 1) = '.' THEN
      m := regexp_match(rest, '^\.([^.\[]*)');
      out := out || m[1]; rest := substr(rest, length(m[1]) + 2);
    ELSIF left(rest, 1) = '[' THEN
      IF left(rest, 3) = '[#]' THEN
        out := out || '#'::text; rest := substr(rest, 4);
        CONTINUE;
      END IF;
      m := regexp_match(rest, '^\[(#-)?(\d+)\]');
      IF m IS NULL THEN RAISE EXCEPTION 'JSON path error near ''%''', rest; END IF;
      IF m[1] IS NOT NULL THEN out := out || ('-' || m[2]); ELSE out := out || m[2]; END IF;
      rest := substr(rest, length(coalesce(m[1], '')) + length(m[2]) + 3);
    ELSE
      RAISE EXCEPTION 'JSON path error near ''%''', rest;
    END IF;
  END LOOP;
  RETURN out;
END $f$;

-- jsonb rendered as SQLite renders JSON: minified (jsonb::text puts a space after every ',' and ':').
CREATE OR REPLACE FUNCTION sqlite_compat.jtext(j jsonb) RETURNS text LANGUAGE sql IMMUTABLE AS $f$
  SELECT regexp_replace(j::text, '("(?:[^"\\]|\\.)*")|[ \t\n\r]+', '\1', 'g')
$f$;

CREATE OR REPLACE FUNCTION sqlite_compat.jsonb_scalar_text(j jsonb) RETURNS text LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE jsonb_typeof(j)
    WHEN 'null' THEN NULL
    WHEN 'string' THEN j #>> '{}'
    WHEN 'boolean' THEN CASE WHEN j = 'true'::jsonb THEN '1' ELSE '0' END
    WHEN 'number' THEN j #>> '{}'
    ELSE sqlite_compat.jtext(j) END
$f$;

CREATE OR REPLACE FUNCTION sqlite_compat.json_extract(doc text, path text) RETURNS text LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN doc IS NULL OR path IS NULL THEN NULL
              ELSE sqlite_compat.jsonb_scalar_text(doc::jsonb #> sqlite_compat.json_path(path)) END
$f$;

CREATE OR REPLACE FUNCTION sqlite_compat.json_extract(doc text, VARIADIC paths text[]) RETURNS text LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN doc IS NULL THEN NULL
    ELSE (SELECT sqlite_compat.jtext(jsonb_agg(doc::jsonb #> sqlite_compat.json_path(p) ORDER BY o)) FROM unnest(paths) WITH ORDINALITY AS u(p, o)) END
$f$;

-- ``->>`` / ``->`` on text documents (SQLite 3.38+ operators).
CREATE OR REPLACE FUNCTION sqlite_compat.json_arrow2(doc text, path text) RETURNS text LANGUAGE sql IMMUTABLE AS $f$
  SELECT sqlite_compat.json_extract(doc, CASE WHEN left(path, 1) = '$' THEN path ELSE '$.' || path END)
$f$;

CREATE OR REPLACE FUNCTION sqlite_compat.json_valid(doc text) RETURNS boolean LANGUAGE plpgsql IMMUTABLE AS $f$
BEGIN
  IF doc IS NULL THEN RETURN NULL; END IF;
  PERFORM doc::jsonb; RETURN true;
EXCEPTION WHEN others THEN RETURN false;
END $f$;

DROP FUNCTION IF EXISTS sqlite_compat.json(text);
-- json(doc): validated and minified, keys kept in their written order (as SQLite).
CREATE OR REPLACE FUNCTION sqlite_compat.json(doc text) RETURNS text LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN doc IS NULL THEN NULL
              ELSE regexp_replace((doc::json)::text, '("(?:[^"\\]|\\.)*")|[ \t\n\r]+', '\1', 'g') END
$f$;

-- json_extract compared with a number: the JSON number (booleans as 1/0), NULL for anything else.
CREATE OR REPLACE FUNCTION sqlite_compat.json_extract_num(doc text, path text) RETURNS double precision LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE jsonb_typeof(v) WHEN 'number' THEN (v #>> '{}')::double precision
                              WHEN 'boolean' THEN CASE WHEN v = 'true'::jsonb THEN 1 ELSE 0 END END
  FROM (SELECT CASE WHEN doc IS NULL OR path IS NULL THEN NULL ELSE doc::jsonb #> sqlite_compat.json_path(path) END AS v) s
$f$;

-- json_extract as a JSON value (an argument of json_set / json_object keeps its JSON type).
CREATE OR REPLACE FUNCTION sqlite_compat.json_extract_jsonb(doc text, path text) RETURNS jsonb LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN doc IS NULL OR path IS NULL THEN NULL ELSE doc::jsonb #> sqlite_compat.json_path(path) END
$f$;

CREATE OR REPLACE FUNCTION sqlite_compat.json_type(doc text, path text DEFAULT '$') RETURNS text LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN doc IS NULL THEN NULL ELSE (
    SELECT CASE jsonb_typeof(v)
      WHEN 'object' THEN 'object' WHEN 'array' THEN 'array' WHEN 'string' THEN 'text'
      WHEN 'boolean' THEN CASE WHEN v = 'true'::jsonb THEN 'true' ELSE 'false' END
      WHEN 'null' THEN 'null'
      WHEN 'number' THEN CASE WHEN (v #>> '{}') ~ '^-?\d+$' THEN 'integer' ELSE 'real' END END
    FROM (SELECT doc::jsonb #> sqlite_compat.json_path(path) AS v) s) END
$f$;

CREATE OR REPLACE FUNCTION sqlite_compat.json_array_length(doc text, path text DEFAULT '$') RETURNS bigint LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN doc IS NULL THEN NULL ELSE (
    SELECT CASE WHEN jsonb_typeof(v) = 'array' THEN jsonb_array_length(v)::bigint WHEN v IS NULL THEN NULL ELSE 0 END
    FROM (SELECT doc::jsonb #> sqlite_compat.json_path(path) AS v) s) END
$f$;

-- jv(x): a SQL value as the JSON value SQLite's json functions would store for it.
CREATE OR REPLACE FUNCTION sqlite_compat.jv(v text) RETURNS jsonb LANGUAGE sql IMMUTABLE AS $f$ SELECT to_jsonb(v) $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.jv(v bigint) RETURNS jsonb LANGUAGE sql IMMUTABLE AS $f$ SELECT to_jsonb(v) $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.jv(v integer) RETURNS jsonb LANGUAGE sql IMMUTABLE AS $f$ SELECT to_jsonb(v) $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.jv(v smallint) RETURNS jsonb LANGUAGE sql IMMUTABLE AS $f$ SELECT to_jsonb(v) $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.jv(v double precision) RETURNS jsonb LANGUAGE sql IMMUTABLE AS $f$ SELECT to_jsonb(v) $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.jv(v numeric) RETURNS jsonb LANGUAGE sql IMMUTABLE AS $f$ SELECT to_jsonb(v) $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.jv(v boolean) RETURNS jsonb LANGUAGE sql IMMUTABLE AS $f$ SELECT to_jsonb(v) $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.jv(v json) RETURNS jsonb LANGUAGE sql IMMUTABLE AS $f$ SELECT v::jsonb $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.jv(v jsonb) RETURNS jsonb LANGUAGE sql IMMUTABLE AS $f$ SELECT v $f$;

CREATE OR REPLACE FUNCTION sqlite_compat.jsonb_set_path(doc jsonb, path text[], val jsonb, mode text) RETURNS jsonb
LANGUAGE plpgsql IMMUTABLE AS $f$
DECLARE parent jsonb; exists_ boolean; i int;
BEGIN
  IF cardinality(path) = 0 THEN
    IF mode = 'insert' THEN RETURN doc; END IF;
    RETURN val;
  END IF;
  IF path[cardinality(path)] = '#' THEN exists_ := false; ELSE
  exists_ := (doc #> path) IS NOT NULL OR (jsonb_typeof(doc #> path[1:cardinality(path)-1]) = 'object'
             AND (doc #> path[1:cardinality(path)-1]) ? path[cardinality(path)]);
  END IF;
  IF mode = 'insert' AND exists_ THEN RETURN doc; END IF;
  IF mode = 'replace' AND NOT exists_ THEN RETURN doc; END IF;
  -- create missing intermediate objects (SQLite json_set does)
  FOR i IN 1 .. cardinality(path) - 1 LOOP
    IF doc #> path[1:i] IS NULL OR jsonb_typeof(doc #> path[1:i]) = 'null' THEN
      doc := jsonb_set(doc, path[1:i], '{}'::jsonb, true);
    END IF;
  END LOOP;
  parent := doc #> path[1:cardinality(path)-1];
  IF jsonb_typeof(parent) = 'array' AND (path[cardinality(path)] = '#' OR (path[cardinality(path)] ~ '^\d+$'
     AND path[cardinality(path)]::int >= jsonb_array_length(parent))) THEN
    IF mode = 'replace' THEN RETURN doc; END IF;
    IF jsonb_array_length(parent) = 0 THEN
      RETURN jsonb_set(doc, path[1:cardinality(path)-1], jsonb_build_array(val), true);
    END IF;
    RETURN jsonb_insert(doc, path[1:cardinality(path)-1] || '-1'::text, val, true);
  END IF;
  RETURN jsonb_set(doc, path, val, true);
END $f$;

CREATE OR REPLACE FUNCTION sqlite_compat.json_mutate(doc text, mode text, VARIADIC pairs jsonb[]) RETURNS text
LANGUAGE plpgsql IMMUTABLE AS $f$
DECLARE j jsonb; k int;
BEGIN
  IF doc IS NULL THEN RETURN NULL; END IF;
  j := doc::jsonb;
  k := 1;
  WHILE k < cardinality(pairs) LOOP
    j := sqlite_compat.jsonb_set_path(j, sqlite_compat.json_path(pairs[k] #>> '{}'), coalesce(pairs[k + 1], 'null'::jsonb), mode);
    k := k + 2;
  END LOOP;
  RETURN sqlite_compat.jtext(j);
END $f$;

CREATE OR REPLACE FUNCTION sqlite_compat.json_remove(doc text, VARIADIC paths text[]) RETURNS text LANGUAGE plpgsql IMMUTABLE AS $f$
DECLARE j jsonb; p text;
BEGIN
  IF doc IS NULL THEN RETURN NULL; END IF;
  j := doc::jsonb;
  FOREACH p IN ARRAY paths LOOP
    j := j #- sqlite_compat.json_path(p);
  END LOOP;
  RETURN sqlite_compat.jtext(j);
END $f$;

CREATE OR REPLACE FUNCTION sqlite_compat.jsonb_merge_patch(target jsonb, patch jsonb) RETURNS jsonb LANGUAGE plpgsql IMMUTABLE AS $f$
DECLARE k text; v jsonb;
BEGIN
  IF jsonb_typeof(patch) <> 'object' THEN RETURN patch; END IF;
  IF target IS NULL OR jsonb_typeof(target) <> 'object' THEN target := '{}'::jsonb; END IF;
  FOR k, v IN SELECT * FROM jsonb_each(patch) LOOP
    IF jsonb_typeof(v) = 'null' THEN target := target - k;
    ELSE target := jsonb_set(target, ARRAY[k], sqlite_compat.jsonb_merge_patch(target -> k, v), true);
    END IF;
  END LOOP;
  RETURN target;
END $f$;

CREATE OR REPLACE FUNCTION sqlite_compat.json_patch(doc text, patch text) RETURNS text LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN doc IS NULL OR patch IS NULL THEN NULL
              ELSE sqlite_compat.jtext(sqlite_compat.jsonb_merge_patch(doc::jsonb, patch::jsonb)) END
$f$;

CREATE OR REPLACE FUNCTION sqlite_compat.json_quote(v text) RETURNS text LANGUAGE sql IMMUTABLE AS $f$ SELECT sqlite_compat.jtext(to_jsonb(v)) $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.json_quote(v double precision) RETURNS text LANGUAGE sql IMMUTABLE AS $f$ SELECT to_jsonb(v)::text $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.json_quote(v bigint) RETURNS text LANGUAGE sql IMMUTABLE AS $f$ SELECT to_jsonb(v)::text $f$;

-- json_each / json_tree (top level only for json_tree's common use): SQLite column set.
CREATE OR REPLACE FUNCTION sqlite_compat.json_each(text, text DEFAULT '$')
RETURNS TABLE(key text, value text, type text, atom text, id bigint, parent bigint, fullkey text, path text)
LANGUAGE plpgsql IMMUTABLE AS $f$
DECLARE j jsonb; root text := $2;
BEGIN
  IF $1 IS NULL THEN RETURN; END IF;
  j := $1::jsonb #> sqlite_compat.json_path(root);
  IF j IS NULL THEN RETURN; END IF;
  IF jsonb_typeof(j) = 'array' THEN
    RETURN QUERY SELECT (e.o - 1)::text, sqlite_compat.jsonb_scalar_text(e.v),
      sqlite_compat.json_type(e.v::text), CASE WHEN jsonb_typeof(e.v) IN ('object', 'array') THEN NULL ELSE sqlite_compat.jsonb_scalar_text(e.v) END,
      e.o, NULL::bigint, root || '[' || (e.o - 1) || ']', root
      FROM jsonb_array_elements(j) WITH ORDINALITY AS e(v, o);
  ELSIF jsonb_typeof(j) = 'object' THEN
    RETURN QUERY SELECT e.k, sqlite_compat.jsonb_scalar_text(e.v),
      sqlite_compat.json_type(e.v::text), CASE WHEN jsonb_typeof(e.v) IN ('object', 'array') THEN NULL ELSE sqlite_compat.jsonb_scalar_text(e.v) END,
      e.o, NULL::bigint, root || '.' || e.k, root
      FROM jsonb_each(j) WITH ORDINALITY AS e(k, v, o);
  ELSE
    RETURN QUERY SELECT NULL::text, sqlite_compat.jsonb_scalar_text(j), sqlite_compat.json_type(j::text),
      sqlite_compat.jsonb_scalar_text(j), 1::bigint, NULL::bigint, root, root;
  END IF;
END $f$;

CREATE OR REPLACE FUNCTION sqlite_compat.json_tree(text, text DEFAULT '$')
RETURNS TABLE(key text, value text, type text, atom text, id bigint, parent bigint, fullkey text, path text)
LANGUAGE sql IMMUTABLE AS $f$ SELECT * FROM sqlite_compat.json_each($1, $2) $f$;

-- json_group_array / json_group_object as aggregates over jv() values.
CREATE OR REPLACE FUNCTION sqlite_compat.jga_sfunc(acc jsonb, v jsonb) RETURNS jsonb LANGUAGE sql IMMUTABLE AS $f$
  SELECT coalesce(acc, '[]'::jsonb) || jsonb_build_array(coalesce(v, 'null'::jsonb))
$f$;
CREATE OR REPLACE FUNCTION sqlite_compat.jga_final(acc jsonb) RETURNS text LANGUAGE sql IMMUTABLE AS $f$
  SELECT sqlite_compat.jtext(coalesce(acc, '[]'::jsonb))
$f$;
DROP AGGREGATE IF EXISTS sqlite_compat.json_group_array(jsonb);
CREATE AGGREGATE sqlite_compat.json_group_array(jsonb) (SFUNC = sqlite_compat.jga_sfunc, STYPE = jsonb, FINALFUNC = sqlite_compat.jga_final);

CREATE OR REPLACE FUNCTION sqlite_compat.jgo_sfunc(acc jsonb, k text, v jsonb) RETURNS jsonb LANGUAGE sql IMMUTABLE AS $f$
  SELECT coalesce(acc, '{}'::jsonb) || jsonb_build_object(k, coalesce(v, 'null'::jsonb))
$f$;
DROP AGGREGATE IF EXISTS sqlite_compat.json_group_object(text, jsonb);
CREATE AGGREGATE sqlite_compat.json_group_object(text, jsonb) (SFUNC = sqlite_compat.jgo_sfunc, STYPE = jsonb, FINALFUNC = sqlite_compat.jga_final);

-- json_object / json_array over jv() values (sqltranslate wraps the arguments).
CREATE OR REPLACE FUNCTION sqlite_compat.json_object_v(VARIADIC kv jsonb[]) RETURNS text LANGUAGE plpgsql IMMUTABLE AS $f$
DECLARE j jsonb := '{}'::jsonb; k int := 1;
BEGIN
  IF kv IS NULL THEN RETURN '{}'; END IF;
  WHILE k < cardinality(kv) LOOP
    j := j || jsonb_build_object(kv[k] #>> '{}', coalesce(kv[k + 1], 'null'::jsonb)); k := k + 2;
  END LOOP;
  RETURN sqlite_compat.jtext(j);
END $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.json_object_v() RETURNS text LANGUAGE sql IMMUTABLE AS $f$ SELECT '{}'::text $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.json_array_v(VARIADIC vs jsonb[]) RETURNS text LANGUAGE sql IMMUTABLE AS $f$
  SELECT sqlite_compat.jtext(coalesce(jsonb_agg(coalesce(v, 'null'::jsonb) ORDER BY o), '[]'::jsonb)) FROM unnest(vs) WITH ORDINALITY AS u(v, o)
$f$;
CREATE OR REPLACE FUNCTION sqlite_compat.json_array_v() RETURNS text LANGUAGE sql IMMUTABLE AS $f$ SELECT '[]'::text $f$;

-- ── strings / misc scalars ────────────────────────────────────────────────────────────────────
CREATE OR REPLACE FUNCTION sqlite_compat.substr(v text, f bigint) RETURNS text LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN f < 0 THEN right(v, (-f)::int) WHEN f = 0 THEN v ELSE substr(v, f::int) END
$f$;
CREATE OR REPLACE FUNCTION sqlite_compat.substr(v text, f bigint, n bigint) RETURNS text LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN f < 0 THEN substr(v, greatest(length(v) + f::int + 1, 1), n::int)
              WHEN f = 0 THEN substr(v, 1, greatest(n::int - 1, 0)) ELSE substr(v, f::int, n::int) END
$f$;
CREATE OR REPLACE FUNCTION sqlite_compat.substr(v bigint, f bigint, n bigint) RETURNS text LANGUAGE sql IMMUTABLE AS $f$
  SELECT sqlite_compat.substr(v::text, f, n)
$f$;
-- char(n): NUL is stored as U+FFFF (postgres text cannot hold NUL; see facade.NUL_STAND_IN).
CREATE OR REPLACE FUNCTION sqlite_compat.chr(v bigint) RETURNS text LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN v = 0 THEN chr(65535) ELSE chr(v::int) END
$f$;

-- OFFSET ?: a negative offset means none.
CREATE OR REPLACE FUNCTION sqlite_compat.off(v bigint) RETURNS bigint LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN v < 0 THEN 0 ELSE v END
$f$;

-- sum()/total() over a condition (SQLite's booleans are 0/1).
CREATE OR REPLACE FUNCTION sqlite_compat.bool_sum_step(s bigint, v boolean) RETURNS bigint LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN v IS NULL THEN s ELSE coalesce(s, 0) + v::int END
$f$;
DO $d$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                 WHERE n.nspname = 'sqlite_compat' AND p.proname = 'sum' AND p.proargtypes::text = 'bool'::regtype::oid::text) THEN
    CREATE AGGREGATE sqlite_compat.sum(boolean) (sfunc = sqlite_compat.bool_sum_step, stype = bigint);
  END IF;
END $d$;

-- integer = text (a json_each value against an INTEGER column): SQLite compares the number the text spells.
CREATE OR REPLACE FUNCTION sqlite_compat.int_eq_text(a bigint, b text) RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN a IS NULL OR b IS NULL THEN NULL
              WHEN b ~ '^\s*[-+]?\d+(\.0*)?\s*$' THEN a = trim(b)::numeric
              ELSE false END
$f$;
CREATE OR REPLACE FUNCTION sqlite_compat.text_eq_int(a text, b bigint) RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$
  SELECT sqlite_compat.int_eq_text(b, a)
$f$;
DO $d$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_operator o JOIN pg_namespace n ON n.oid = o.oprnamespace
                 WHERE n.nspname = 'sqlite_compat' AND o.oprname = '=' AND o.oprleft = 'bigint'::regtype AND o.oprright = 'text'::regtype) THEN
    CREATE OPERATOR sqlite_compat.= (leftarg = bigint, rightarg = text, function = sqlite_compat.int_eq_text, commutator = OPERATOR(sqlite_compat.=));
    CREATE OPERATOR sqlite_compat.= (leftarg = text, rightarg = bigint, function = sqlite_compat.text_eq_int, commutator = OPERATOR(sqlite_compat.=));
  END IF;
END $d$;

-- A value stored into a TEXT-affinity column, rendered as SQLite renders it (a REAL as "%!.15g").
CREATE OR REPLACE FUNCTION sqlite_compat.as_text(v text) RETURNS text LANGUAGE sql IMMUTABLE AS $f$ SELECT v $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.as_text(v bigint) RETURNS text LANGUAGE sql IMMUTABLE AS $f$ SELECT v::text $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.as_text(v bytea) RETURNS text LANGUAGE sql IMMUTABLE AS $f$
  SELECT convert_from(v, 'UTF8')
$f$;
CREATE OR REPLACE FUNCTION sqlite_compat.as_text(v double precision) RETURNS text LANGUAGE plpgsql IMMUTABLE AS $f$
DECLARE sci text; m numeric; e int; txt text;
BEGIN
  IF v IS NULL OR v <> v THEN RETURN NULL; END IF;
  IF v = 'Infinity'::float8 THEN RETURN 'Inf'; END IF;
  IF v = '-Infinity'::float8 THEN RETURN '-Inf'; END IF;
  IF v = 0 THEN RETURN '0.0'; END IF;
  -- 15 significant digits, as SQLite's "%!.15g"; to_char normalizes the mantissa, subnormals included
  sci := trim(to_char(v, '9.99999999999999EEEE'));
  m := split_part(sci, 'e', 1)::numeric;
  e := split_part(sci, 'e', 2)::int;
  IF e < -4 OR e >= 15 THEN
    txt := m::text;
    IF position('.' IN txt) > 0 THEN txt := rtrim(rtrim(txt, '0'), '.'); END IF;
    IF position('.' IN txt) = 0 THEN txt := txt || '.0'; END IF;
    RETURN txt || 'e' || CASE WHEN e < 0 THEN '-' ELSE '+' END
           || CASE WHEN abs(e) < 10 THEN '0' ELSE '' END || abs(e)::text;
  END IF;
  txt := round(m * power(10::numeric, e), greatest(14 - e, 0))::text;
  IF position('.' IN txt) > 0 THEN txt := rtrim(rtrim(txt, '0'), '.'); END IF;
  IF position('.' IN txt) = 0 THEN txt := txt || '.0'; END IF;
  RETURN txt;
END $f$;

-- SQLite's length(), LIKE and GLOB read a string up to its first NUL (stored here as U+FFFF).
CREATE OR REPLACE FUNCTION sqlite_compat.cstr(v text) RETURNS text LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN strpos(v, chr(65535)) > 0 THEN split_part(v, chr(65535), 1) ELSE v END
$f$;
-- lower() / upper() fold ASCII only, LIKE is ASCII case-insensitive with no default escape (as SQLite).
CREATE OR REPLACE FUNCTION sqlite_compat.lower(v text) RETURNS text LANGUAGE sql IMMUTABLE AS $f$
  SELECT translate(v, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')
$f$;
CREATE OR REPLACE FUNCTION sqlite_compat.upper(v text) RETURNS text LANGUAGE sql IMMUTABLE AS $f$
  SELECT translate(v, 'abcdefghijklmnopqrstuvwxyz', 'ABCDEFGHIJKLMNOPQRSTUVWXYZ')
$f$;
CREATE OR REPLACE FUNCTION sqlite_compat.like(v text, pattern text) RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$
  SELECT sqlite_compat.lower(sqlite_compat.cstr(v)) LIKE sqlite_compat.lower(pattern) ESCAPE ''
$f$;
CREATE OR REPLACE FUNCTION sqlite_compat.like(v text, pattern text, esc text) RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$
  SELECT sqlite_compat.lower(sqlite_compat.cstr(v)) LIKE sqlite_compat.lower(pattern) ESCAPE esc
$f$;

-- hermes_inside_tree(cwd) (a Python function upstream registers): cwd is one of the roots or under one.
CREATE OR REPLACE FUNCTION sqlite_compat.inside_tree(roots text, cwd text) RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$
  SELECT coalesce(cwd, '') <> '' AND EXISTS (
    SELECT 1 FROM jsonb_array_elements_text(roots::jsonb) AS r(root),
         LATERAL (SELECT rtrim(replace(cwd, E'\\', '/'), '/') AS k) AS c
    WHERE c.k = r.root OR left(c.k, length(r.root) + 1) = r.root || '/')
$f$;

-- LIMIT ?: a negative limit means no limit in SQLite.
CREATE OR REPLACE FUNCTION sqlite_compat.lim(v bigint) RETURNS bigint LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN v < 0 THEN NULL ELSE v END
$f$;

-- truthy(x): SQLite's truth of any value used as a condition (numeric value <> 0).
CREATE OR REPLACE FUNCTION sqlite_compat.truthy(v text) RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN v IS NULL THEN NULL
              ELSE coalesce((substring(ltrim(v) from '^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?'))::double precision, 0) <> 0 END
$f$;
CREATE OR REPLACE FUNCTION sqlite_compat.truthy(v bigint) RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$ SELECT v <> 0 $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.truthy(v double precision) RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$ SELECT v <> 0 $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.truthy(v numeric) RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$ SELECT v <> 0 $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.truthy(v boolean) RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$ SELECT v $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.truthy(v integer) RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$ SELECT v <> 0 $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.instr(h text, n text) RETURNS bigint LANGUAGE sql IMMUTABLE AS $f$ SELECT strpos(h, n)::bigint $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.ifnull(a anycompatible, b anycompatible) RETURNS anycompatible LANGUAGE sql IMMUTABLE AS $f$ SELECT coalesce(a, b) $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.iif(c boolean, a anycompatible, b anycompatible) RETURNS anycompatible LANGUAGE sql IMMUTABLE AS $f$ SELECT CASE WHEN c THEN a ELSE b END $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.iif(c bigint, a anycompatible, b anycompatible) RETURNS anycompatible LANGUAGE sql IMMUTABLE AS $f$ SELECT CASE WHEN c <> 0 THEN a ELSE b END $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.likely(v anyelement) RETURNS anyelement LANGUAGE sql IMMUTABLE AS $f$ SELECT v $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.unlikely(v anyelement) RETURNS anyelement LANGUAGE sql IMMUTABLE AS $f$ SELECT v $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.likelihood(v anyelement, p double precision) RETURNS anyelement LANGUAGE sql IMMUTABLE AS $f$ SELECT v $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.typeof(v anyelement) RETURNS text LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN v IS NULL THEN 'null'
    WHEN pg_typeof(v) IN ('bigint'::regtype, 'integer'::regtype, 'smallint'::regtype, 'boolean'::regtype) THEN 'integer'
    WHEN pg_typeof(v) IN ('double precision'::regtype, 'real'::regtype, 'numeric'::regtype) THEN 'real'
    WHEN pg_typeof(v) = 'bytea'::regtype THEN 'blob' ELSE 'text' END
$f$;
CREATE OR REPLACE FUNCTION sqlite_compat.typeof(v text) RETURNS text LANGUAGE sql IMMUTABLE AS $f$ SELECT CASE WHEN v IS NULL THEN 'null' ELSE 'text' END $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.length(v text) RETURNS bigint LANGUAGE sql IMMUTABLE AS $f$ SELECT length(sqlite_compat.cstr(v))::bigint $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.length(v bytea) RETURNS bigint LANGUAGE sql IMMUTABLE AS $f$ SELECT octet_length(v)::bigint $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.length(v bigint) RETURNS bigint LANGUAGE sql IMMUTABLE AS $f$ SELECT length(v::text)::bigint $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.length(v double precision) RETURNS bigint LANGUAGE sql IMMUTABLE AS $f$ SELECT length(v::text)::bigint $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.round(v double precision, n integer) RETURNS double precision LANGUAGE sql IMMUTABLE AS $f$ SELECT round(v::numeric, n)::double precision $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.round(v double precision, n bigint) RETURNS double precision LANGUAGE sql IMMUTABLE AS $f$ SELECT round(v::numeric, n::int)::double precision $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.randomblob(n integer) RETURNS bytea LANGUAGE sql VOLATILE AS $f$
  SELECT decode(string_agg(lpad(to_hex((random() * 255)::int), 2, '0'), ''), 'hex') FROM generate_series(1, greatest(n, 1))
$f$;
CREATE OR REPLACE FUNCTION sqlite_compat.zeroblob(n integer) RETURNS bytea LANGUAGE sql IMMUTABLE AS $f$ SELECT decode(repeat('00', greatest(n, 0)), 'hex') $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.hex(v bytea) RETURNS text LANGUAGE sql IMMUTABLE AS $f$ SELECT upper(encode(v, 'hex')) $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.hex(v text) RETURNS text LANGUAGE sql IMMUTABLE AS $f$ SELECT upper(encode(convert_to(v, 'UTF8'), 'hex')) $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.unicode(v text) RETURNS bigint LANGUAGE sql IMMUTABLE AS $f$ SELECT ascii(v)::bigint $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.raise_abort(msg text) RETURNS text LANGUAGE plpgsql AS $f$
BEGIN RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = msg; END $f$;

-- GLOB: case-sensitive *, ?, [...] (SQLite semantics); operators ~# and !~#.
CREATE OR REPLACE FUNCTION sqlite_compat.glob_to_regex(p text) RETURNS text LANGUAGE plpgsql IMMUTABLE STRICT AS $f$
DECLARE out text := '^'; i int := 1; c text; n int := length(p); j int;
BEGIN
  WHILE i <= n LOOP
    c := substr(p, i, 1);
    IF c = '*' THEN out := out || '.*';
    ELSIF c = '?' THEN out := out || '.';
    ELSIF c = '[' THEN
      j := strpos(substr(p, i + 1), ']');
      IF j = 0 THEN out := out || '\['; ELSE
        out := out || '[' || replace(regexp_replace(substr(p, i + 1, j - 1), '^\^', '^'), '\', '\\') || ']';
        i := i + j;
      END IF;
    ELSIF c ~ '[.^$+(){}|\\]' THEN out := out || '\' || c;
    ELSE out := out || c;
    END IF;
    i := i + 1;
  END LOOP;
  RETURN out || '$';
END $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.glob_match(s text, p text) RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$
  SELECT sqlite_compat.cstr(s) ~ sqlite_compat.glob_to_regex(p)
$f$;
CREATE OR REPLACE FUNCTION sqlite_compat.glob_nomatch(s text, p text) RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$
  SELECT NOT (sqlite_compat.cstr(s) ~ sqlite_compat.glob_to_regex(p))
$f$;
CREATE OR REPLACE FUNCTION sqlite_compat.glob(p text, s text) RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$
  SELECT sqlite_compat.cstr(s) ~ sqlite_compat.glob_to_regex(p)
$f$;
DO $d$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_operator o JOIN pg_namespace n ON n.oid = o.oprnamespace WHERE n.nspname = 'sqlite_compat' AND o.oprname = '~#') THEN
    CREATE OPERATOR sqlite_compat.~# (LEFTARG = text, RIGHTARG = text, FUNCTION = sqlite_compat.glob_match);
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_operator o JOIN pg_namespace n ON n.oid = o.oprnamespace WHERE n.nspname = 'sqlite_compat' AND o.oprname = '!~#') THEN
    CREATE OPERATOR sqlite_compat.!~# (LEFTARG = text, RIGHTARG = text, FUNCTION = sqlite_compat.glob_nomatch);
  END IF;
END $d$;

-- boolean ⇄ integer comparisons (SQLite has no boolean type: json_valid(x) = 1, flag = TRUE ...)
CREATE OR REPLACE FUNCTION sqlite_compat.bool_eq_int(a boolean, b bigint) RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$ SELECT a::int = b $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.int_eq_bool(a bigint, b boolean) RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$ SELECT a = b::int $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.bool_ne_int(a boolean, b bigint) RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$ SELECT a::int <> b $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.int_ne_bool(a bigint, b boolean) RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$ SELECT a <> b::int $f$;
DO $d$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_operator o JOIN pg_namespace n ON n.oid = o.oprnamespace
                 WHERE n.nspname = 'sqlite_compat' AND o.oprname = '=' AND o.oprleft = 'boolean'::regtype) THEN
    CREATE OPERATOR sqlite_compat.= (LEFTARG = boolean, RIGHTARG = bigint, FUNCTION = sqlite_compat.bool_eq_int);
    CREATE OPERATOR sqlite_compat.= (LEFTARG = bigint, RIGHTARG = boolean, FUNCTION = sqlite_compat.int_eq_bool);
    CREATE OPERATOR sqlite_compat.<> (LEFTARG = boolean, RIGHTARG = bigint, FUNCTION = sqlite_compat.bool_ne_int);
    CREATE OPERATOR sqlite_compat.<> (LEFTARG = bigint, RIGHTARG = boolean, FUNCTION = sqlite_compat.int_ne_bool);
  END IF;
END $d$;

-- group_concat / total aggregates
CREATE OR REPLACE FUNCTION sqlite_compat.gc_sfunc(acc text, v text, sep text) RETURNS text LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN v IS NULL THEN acc WHEN acc IS NULL THEN v ELSE acc || sep || v END
$f$;
CREATE OR REPLACE FUNCTION sqlite_compat.gc_sfunc1(acc text, v text) RETURNS text LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN v IS NULL THEN acc WHEN acc IS NULL THEN v ELSE acc || ',' || v END
$f$;
DROP AGGREGATE IF EXISTS sqlite_compat.group_concat(text, text);
CREATE AGGREGATE sqlite_compat.group_concat(text, text) (SFUNC = sqlite_compat.gc_sfunc, STYPE = text);
DROP AGGREGATE IF EXISTS sqlite_compat.group_concat(text);
CREATE AGGREGATE sqlite_compat.group_concat(text) (SFUNC = sqlite_compat.gc_sfunc1, STYPE = text);
CREATE OR REPLACE FUNCTION sqlite_compat.total_sfunc(acc double precision, v double precision) RETURNS double precision LANGUAGE sql IMMUTABLE AS $f$
  SELECT acc + coalesce(v, 0)
$f$;
DROP AGGREGATE IF EXISTS sqlite_compat.total(double precision);
CREATE AGGREGATE sqlite_compat.total(double precision) (SFUNC = sqlite_compat.total_sfunc, STYPE = double precision, INITCOND = '0');

-- ── date / time (UTC, SQLite text formats) ────────────────────────────────────────────────────
CREATE OR REPLACE FUNCTION sqlite_compat.ts_of(v text, mods text[]) RETURNS timestamp LANGUAGE plpgsql STABLE AS $f$
DECLARE t timestamp; m text; unixmod boolean := false; amt double precision; unit text; mm text[];
BEGIN
  IF v IS NULL THEN RETURN NULL; END IF;
  IF mods IS NOT NULL THEN unixmod := 'unixepoch' = ANY(mods) OR 'auto' = ANY(mods); END IF;
  IF lower(v) = 'now' THEN t := (now() AT TIME ZONE 'UTC');
  ELSIF unixmod OR v ~ '^-?\d+(\.\d+)?$' AND unixmod THEN t := to_timestamp(v::double precision) AT TIME ZONE 'UTC';
  ELSIF v ~ '^-?\d+(\.\d+)?$' THEN t := timestamp '4714-11-24 12:00:00 BC' + (v::double precision * interval '1 day');
  ELSE t := v::timestamp;
  END IF;
  IF mods IS NOT NULL THEN
    FOREACH m IN ARRAY mods LOOP
      mm := regexp_match(lower(trim(m)), '^([+-]?\d+(?:\.\d+)?)\s*(second|minute|hour|day|month|year)s?$');
      IF mm IS NOT NULL THEN
        t := t + (mm[1] || ' ' || mm[2])::interval;
      ELSIF lower(m) = 'start of day' THEN t := date_trunc('day', t);
      ELSIF lower(m) = 'start of month' THEN t := date_trunc('month', t);
      ELSIF lower(m) = 'start of year' THEN t := date_trunc('year', t);
      END IF;
    END LOOP;
  END IF;
  RETURN t;
END $f$;
CREATE OR REPLACE FUNCTION sqlite_compat.datetime(v text, VARIADIC mods text[] DEFAULT NULL) RETURNS text LANGUAGE sql STABLE AS $f$
  SELECT to_char(sqlite_compat.ts_of(v, mods), 'YYYY-MM-DD HH24:MI:SS')
$f$;
CREATE OR REPLACE FUNCTION sqlite_compat.datetime(v double precision, VARIADIC mods text[] DEFAULT NULL) RETURNS text LANGUAGE sql STABLE AS $f$
  SELECT to_char(sqlite_compat.ts_of(v::text, mods), 'YYYY-MM-DD HH24:MI:SS')
$f$;
CREATE OR REPLACE FUNCTION sqlite_compat.date(v double precision, VARIADIC mods text[] DEFAULT NULL) RETURNS text LANGUAGE sql STABLE AS $f$
  SELECT to_char(sqlite_compat.ts_of(v::text, mods), 'YYYY-MM-DD')
$f$;
CREATE OR REPLACE FUNCTION sqlite_compat.time(v double precision, VARIADIC mods text[] DEFAULT NULL) RETURNS text LANGUAGE sql STABLE AS $f$
  SELECT to_char(sqlite_compat.ts_of(v::text, mods), 'HH24:MI:SS')
$f$;
CREATE OR REPLACE FUNCTION sqlite_compat.date(v text, VARIADIC mods text[] DEFAULT NULL) RETURNS text LANGUAGE sql STABLE AS $f$
  SELECT to_char(sqlite_compat.ts_of(v, mods), 'YYYY-MM-DD')
$f$;
CREATE OR REPLACE FUNCTION sqlite_compat.time(v text, VARIADIC mods text[] DEFAULT NULL) RETURNS text LANGUAGE sql STABLE AS $f$
  SELECT to_char(sqlite_compat.ts_of(v, mods), 'HH24:MI:SS')
$f$;
CREATE OR REPLACE FUNCTION sqlite_compat.julianday(v text, VARIADIC mods text[] DEFAULT NULL) RETURNS double precision LANGUAGE sql STABLE AS $f$
  SELECT extract(epoch FROM sqlite_compat.ts_of(v, mods) - timestamp '4714-11-24 12:00:00 BC') / 86400.0
$f$;
CREATE OR REPLACE FUNCTION sqlite_compat.unixepoch(v text DEFAULT 'now', VARIADIC mods text[] DEFAULT NULL) RETURNS bigint LANGUAGE sql STABLE AS $f$
  SELECT floor(extract(epoch FROM sqlite_compat.ts_of(v, mods)))::bigint
$f$;
CREATE OR REPLACE FUNCTION sqlite_compat.strftime(fmt text, v text DEFAULT 'now', VARIADIC mods text[] DEFAULT NULL) RETURNS text LANGUAGE plpgsql STABLE AS $f$
DECLARE t timestamp := sqlite_compat.ts_of(v, mods); out text := ''; i int := 1; c text;
BEGIN
  IF t IS NULL THEN RETURN NULL; END IF;
  WHILE i <= length(fmt) LOOP
    c := substr(fmt, i, 1);
    IF c = '%' AND i < length(fmt) THEN
      i := i + 1; c := substr(fmt, i, 1);
      out := out || CASE c
        WHEN 'Y' THEN to_char(t, 'YYYY') WHEN 'm' THEN to_char(t, 'MM') WHEN 'd' THEN to_char(t, 'DD')
        WHEN 'H' THEN to_char(t, 'HH24') WHEN 'M' THEN to_char(t, 'MI') WHEN 'S' THEN to_char(t, 'SS')
        WHEN 'f' THEN to_char(t, 'SS.MS') WHEN 's' THEN floor(extract(epoch FROM t))::bigint::text
        WHEN 'j' THEN to_char(t, 'DDD') WHEN 'w' THEN extract(dow FROM t)::int::text
        WHEN 'W' THEN to_char(t, 'WW') WHEN 'J' THEN (extract(epoch FROM t - timestamp '4714-11-24 12:00:00 BC') / 86400.0)::text
        WHEN '%' THEN '%' ELSE '%' || c END;
    ELSE out := out || c;
    END IF;
    i := i + 1;
  END LOOP;
  RETURN out;
END $f$;
"""


_installed: set[str] = set()
_installed_lock = threading.Lock()


def ensure_compat(conn, dsn_key: str) -> None:
    """Install (or upgrade) the compat schema on *conn*'s database once per process.

    Serialized across processes with an advisory lock so two gateways starting at once never race
    the ``CREATE OR REPLACE`` statements.
    """
    with _installed_lock:
        if dsn_key in _installed:
            return
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('kacrm.sqlite_compat'))")
        current = conn.execute(
            "SELECT to_regclass('sqlite_compat.compat_version') IS NOT NULL").fetchone()[0]
        version = conn.execute("SELECT max(version) FROM sqlite_compat.compat_version").fetchone()[0] if current else None
        if version != COMPAT_VERSION:
            conn.execute(COMPAT_SQL)
            conn.execute("DELETE FROM sqlite_compat.compat_version")
            conn.execute("INSERT INTO sqlite_compat.compat_version(version) VALUES (%s)", (COMPAT_VERSION,))
    with _installed_lock:
        _installed.add(dsn_key)
