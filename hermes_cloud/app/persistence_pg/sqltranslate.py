"""SQLite → PostgreSQL statement translation for the KaCRM postgres persistence backend.

Upstream Hermes repositories (``persistence/sqlite``) speak SQLite's dialect through a
``sqlite3``-shaped connection. The postgres backend reuses those repositories unchanged and
translates each statement here, once per distinct SQL text (``translate`` is cached).

The translation is token-level, never regex over raw text, so string literals, quoted
identifiers and comments are never rewritten. Most SQLite functions are not rewritten at all:
``schema.COMPAT_SQL`` installs SQLite-compatible functions and operators (``json_extract``,
``json_each``, ``instr``, ``iif``, ``group_concat``, the ``GLOB`` operator ``~#`` ...) in the
``sqlite_compat`` schema, which every connection keeps on its ``search_path``.

What is rewritten:

* parameters: ``?`` → ``%s``; ``?NNN`` → ``%s`` with a parameter order; ``:name`` / ``@name`` /
  ``$name`` → ``%(name)s``; every literal ``%`` → ``%%``;
* ``INSERT OR IGNORE`` → ``INSERT ... ON CONFLICT DO NOTHING``; ``INSERT OR REPLACE`` /
  ``REPLACE INTO`` → an upsert on the table's primary key (from the catalog);
* ``x IS y`` / ``x IS NOT y`` (non-NULL ``y``) → ``IS [NOT] DISTINCT FROM``;
* ``LIKE`` → ``ILIKE`` (SQLite's LIKE is case-insensitive), ``GLOB`` → ``~#``;
* scalar ``max(a, b)`` / ``min(a, b)`` → ``GREATEST`` / ``LEAST``;
* ``INDEXED BY`` / ``NOT INDEXED`` dropped; ``LIMIT -1`` → ``LIMIT ALL``;
* ``_rowid_`` / ``oid`` → ``rowid`` (every table carries an explicit ``rowid`` column);
* ``CAST(x AS INTEGER|REAL|BLOB)`` → postgres type names;
* DDL: ``CREATE TABLE`` (types, ``INTEGER PRIMARY KEY``, the explicit ``rowid`` column,
  SQLite-only clauses), ``CREATE INDEX``, ``CREATE VIEW``, ``ALTER TABLE ... ADD COLUMN`` and
  ``CREATE TRIGGER`` (as a plpgsql function plus trigger).

Statements postgres has no equivalent for (``PRAGMA``, transaction control, ``VACUUM``...) are
classified (``Translation.kind``) and answered by the connection facade instead.
"""

from __future__ import annotations

import functools
import hashlib
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Callable, Iterable, Mapping, Optional, Sequence

__all__ = ["Catalog", "Translation", "TranslationError", "translate", "tokenize", "split_statements"]


class TranslationError(ValueError):
    """A statement the translator cannot express in postgres."""


# ── tokens ──────────────────────────────────────────────────────────────────────────────────────

WS, COMMENT, STR, QIDENT, NUM, WORD, PARAM, OP, PUNCT, BLOB, RAW = (
    "ws", "comment", "str", "qident", "num", "word", "param", "op", "punct", "blob", "raw")


@dataclass
class Tok:
    kind: str
    text: str
    cast: str = ""        # appended after a parameter placeholder (``%s::text``)
    typed: bool = False   # a parameter bound with its Python type (a JSON value argument)
    pre: str = ""         # emitted before the token (wrappers that must not disturb paren matching)
    post: str = ""        # emitted after the token

    @property
    def upper(self) -> str:
        return self.text.upper() if self.kind == WORD else ""

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"{self.kind}:{self.text!r}"


_NUM_RE = re.compile(r"0[xX][0-9a-fA-F]+|(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")
_WORD_RE = re.compile(r"[A-Za-z_\u0080-￿][A-Za-z0-9_$\u0080-￿]*")
_OPS = ("||", "<<", ">>", "<=", ">=", "==", "!=", "<>", "->>", "->")


def tokenize(sql: str) -> list[Tok]:
    """Split SQLite SQL into tokens; the concatenated texts reproduce ``sql`` exactly."""
    out: list[Tok] = []
    i, n = 0, len(sql)
    while i < n:
        c = sql[i]
        if c.isspace():
            j = i + 1
            while j < n and sql[j].isspace():
                j += 1
            out.append(Tok(WS, sql[i:j])); i = j; continue
        if c == "-" and sql.startswith("--", i):
            j = sql.find("\n", i)
            j = n if j < 0 else j
            out.append(Tok(COMMENT, sql[i:j])); i = j; continue
        if c == "/" and sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out.append(Tok(COMMENT, sql[i:j])); i = j; continue
        if c in "xX" and i + 1 < n and sql[i + 1] == "'":
            j = sql.find("'", i + 2)
            if j < 0:
                raise TranslationError("unterminated blob literal")
            out.append(Tok(BLOB, sql[i:j + 1])); i = j + 1; continue
        if c == "'":
            j = i + 1
            while True:
                k = sql.find("'", j)
                if k < 0:
                    raise TranslationError("unterminated string literal")
                if k + 1 < n and sql[k + 1] == "'":
                    j = k + 2; continue
                break
            out.append(Tok(STR, sql[i:k + 1])); i = k + 1; continue
        if c in "\"`[":
            close = {"\"": "\"", "`": "`", "[": "]"}[c]
            j = i + 1
            while True:
                k = sql.find(close, j)
                if k < 0:
                    raise TranslationError("unterminated quoted identifier")
                if close != "]" and k + 1 < n and sql[k + 1] == close:
                    j = k + 2; continue
                break
            out.append(Tok(QIDENT, sql[i:k + 1])); i = k + 1; continue
        if c == "?":
            j = i + 1
            while j < n and sql[j].isdigit():
                j += 1
            out.append(Tok(PARAM, sql[i:j])); i = j; continue
        if c in ":@$" and i + 1 < n and (sql[i + 1].isalpha() or sql[i + 1] == "_") and not (c == ":" and i > 0 and sql[i - 1] == ":"):
            m = _WORD_RE.match(sql, i + 1)
            out.append(Tok(PARAM, sql[i:m.end()])); i = m.end(); continue
        if c.isdigit() or (c == "." and i + 1 < n and sql[i + 1].isdigit()):
            m = _NUM_RE.match(sql, i)
            out.append(Tok(NUM, m.group(0))); i = m.end(); continue
        m = _WORD_RE.match(sql, i)
        if m:
            out.append(Tok(WORD, m.group(0))); i = m.end(); continue
        for op in _OPS:
            if sql.startswith(op, i):
                out.append(Tok(OP, op)); i += len(op); break
        else:
            out.append(Tok(PUNCT if c in "(),;." else OP, c)); i += 1
    return out


def _sig(toks: Sequence[Tok]) -> list[int]:
    """Indexes of significant (non-whitespace, non-comment) tokens."""
    return [i for i, t in enumerate(toks) if t.kind not in (WS, COMMENT)]


def split_statements(sql: str) -> list[str]:
    """Split a script on top-level ``;`` (a trigger body's ``BEGIN ... END`` stays whole)."""
    toks = tokenize(sql)
    out, cur, depth, in_trigger, begin_depth = [], [], 0, False, 0
    sig_words: list[str] = []
    for t in toks:
        cur.append(t)
        if t.kind == WORD:
            u = t.upper
            sig_words.append(u)
            if len(sig_words) <= 6 and u == "TRIGGER" and "CREATE" in sig_words:
                in_trigger = True
            if in_trigger and u in ("BEGIN", "CASE"):
                begin_depth += 1
            elif in_trigger and u == "END":
                begin_depth -= 1
        elif t.text == "(":
            depth += 1
        elif t.text == ")":
            depth -= 1
        elif t.text == ";" and depth == 0 and (not in_trigger or begin_depth <= 0):
            text = "".join(x.text for x in cur).strip()
            if text and text != ";":
                out.append(text)
            cur, sig_words, in_trigger, begin_depth = [], [], False, 0
    text = "".join(x.text for x in cur).strip()
    if text:
        out.append(text)
    return [s for s in out if s.strip(" ;\n\t")]


# ── catalog ─────────────────────────────────────────────────────────────────────────────────────


@dataclass
class Catalog:
    """What translation needs to know about the target schema: each table's primary key columns
    (for ``INSERT OR REPLACE``) and which tables alias ``rowid`` to an ``INTEGER PRIMARY KEY``."""

    primary_keys: dict[str, tuple[str, ...]] = field(default_factory=dict)
    integer_pk: dict[str, str] = field(default_factory=dict)
    columns: dict[str, tuple[str, ...]] = field(default_factory=dict)
    text_columns: dict[str, frozenset[str]] = field(default_factory=dict)  # TEXT-affinity columns (lower-case)
    version: int = 0

    def pk(self, table: str) -> tuple[str, ...]:
        return self.primary_keys.get(_unquote(table).lower(), ())

    def rowid_alias(self, table: str) -> Optional[str]:
        return self.integer_pk.get(_unquote(table).lower())


EMPTY_CATALOG = Catalog()


def _unquote(name: str) -> str:
    if len(name) >= 2 and name[0] in "\"`[" and name[-1] in "\"`]":
        return name[1:-1].replace('""', '"')
    return name


def _ident(name: str) -> str:
    """A postgres identifier for an SQLite one (lower-cased unquoted, quoted when needed)."""
    raw = _unquote(name)
    if re.fullmatch(r"[a-z_][a-z0-9_]*", raw) and raw.upper() not in _PG_RESERVED:
        return raw
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", raw) and raw.upper() not in _PG_RESERVED:
        return raw.lower()
    return '"' + raw.replace('"', '""') + '"'


# Words postgres reserves that SQLite schemas may use as bare identifiers.
_PG_RESERVED = frozenset("""
ALL ANALYSE ANALYZE AND ANY ARRAY AS ASC ASYMMETRIC BOTH CASE CAST CHECK COLLATE COLUMN CONSTRAINT CREATE
CURRENT_CATALOG CURRENT_DATE CURRENT_ROLE CURRENT_TIME CURRENT_TIMESTAMP CURRENT_USER DEFAULT DEFERRABLE DESC
DISTINCT DO ELSE END EXCEPT FALSE FETCH FOR FOREIGN FROM GRANT GROUP HAVING IN INITIALLY INTERSECT INTO LATERAL
LEADING LIMIT LOCALTIME LOCALTIMESTAMP NOT NULL OFFSET ON ONLY OR ORDER PLACING PRIMARY REFERENCES RETURNING
SELECT SESSION_USER SOME SYMMETRIC SYSTEM_USER TABLE THEN TO TRAILING TRUE UNION UNIQUE USER USING VARIADIC WHEN
WHERE WINDOW WITH AUTHORIZATION BINARY COLLATION CONCURRENTLY CROSS CURRENT_SCHEMA FREEZE FULL ILIKE INNER IS
ISNULL JOIN LEFT LIKE NATURAL NOTNULL OUTER OVERLAPS RIGHT SIMILAR TABLESAMPLE VERBOSE""".split())
# Words SQLite reserves too: a column named so is already quoted in upstream's SQL.
_SQLITE_RESERVED = frozenset("""
ABORT ACTION ADD AFTER ALL ALTER ALWAYS ANALYZE AND AS ASC ATTACH AUTOINCREMENT BEFORE BEGIN BETWEEN BY CASCADE
CASE CAST CHECK COLLATE COLUMN COMMIT CONFLICT CONSTRAINT CREATE CROSS CURRENT CURRENT_DATE CURRENT_TIME
CURRENT_TIMESTAMP DATABASE DEFAULT DEFERRABLE DEFERRED DELETE DESC DETACH DISTINCT DO DROP EACH ELSE END ESCAPE
EXCEPT EXCLUDE EXCLUSIVE EXISTS EXPLAIN FAIL FILTER FIRST FOLLOWING FOR FOREIGN FROM FULL GENERATED GLOB GROUP
GROUPS HAVING IF IGNORE IMMEDIATE IN INDEX INDEXED INITIALLY INNER INSERT INSTEAD INTERSECT INTO IS ISNULL JOIN
KEY LAST LEFT LIKE LIMIT MATCH MATERIALIZED NATURAL NO NOT NOTHING NOTNULL NULL NULLS OF OFFSET ON OR ORDER
OTHERS OUTER OVER PARTITION PLAN PRAGMA PRECEDING PRIMARY QUERY RAISE RANGE RECURSIVE REFERENCES REGEXP REINDEX
RELEASE RENAME REPLACE RESTRICT RETURNING RIGHT ROLLBACK ROW ROWS SAVEPOINT SELECT SET TABLE TEMP TEMPORARY THEN
TIES TO TRANSACTION TRIGGER UNBOUNDED UNION UNIQUE UPDATE USING VACUUM VALUES VIEW VIRTUAL WHEN WHERE WINDOW WITH
WITHOUT""".split())


# ── translation result ──────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Translation:
    """One translated statement.

    ``kind``: ``sql`` (run ``text``), ``begin`` / ``commit`` / ``rollback`` (transaction control
    the facade owns), ``pragma`` (``pragma`` holds ``(name, argument, assigned_value)``),
    ``noop`` (nothing to run: ``VACUUM``, ``ANALYZE``, ``REINDEX``...), ``changes`` (``SELECT
    changes()``), ``drop_trigger`` (``pragma`` holds ``(trigger_name, if_exists)``) or ``script``
    (``statements`` holds the translated statements, e.g. a trigger's function + trigger).
    ``param_order``: for ``?NNN`` parameters, the 0-based source index each ``%s`` takes.
    ``named``: the statement uses named parameters (pass a mapping).
    ``returns_rowid``: ``RETURNING <rowid alias>`` was appended so the facade can report ``lastrowid``.
    ``typed_params``: positions (in the bound order) of parameters to bind with their Python type.
    """

    kind: str
    text: str = ""
    param_order: Optional[tuple[int, ...]] = None
    named: bool = False
    returns_rowid: bool = False
    pragma: Optional[tuple] = None
    statements: tuple["Translation", ...] = ()
    is_select: bool = False
    is_ddl: bool = False
    typed_params: tuple[int, ...] = ()
    typed_names: tuple[str, ...] = ()
    returns_rowid_column: str = ""


# ── the translator ──────────────────────────────────────────────────────────────────────────────

_TYPE_MAP = {
    "INTEGER": "bigint", "INT": "bigint", "BIGINT": "bigint", "SMALLINT": "bigint", "TINYINT": "bigint",
    "MEDIUMINT": "bigint", "INT2": "bigint", "INT8": "bigint", "UNSIGNED": "bigint",
    "REAL": "double precision", "DOUBLE": "double precision", "FLOAT": "double precision",
    "NUMERIC": "numeric", "DECIMAL": "numeric",
    "TEXT": "text", "CLOB": "text", "VARCHAR": "text", "CHAR": "text", "NCHAR": "text", "NVARCHAR": "text",
    "BLOB": "bytea", "BOOLEAN": "bigint", "BOOL": "bigint", "DATETIME": "text", "DATE": "text", "TIMESTAMP": "text",
    "JSON": "text", "ANY": "text",
}

_SCALAR_MINMAX = {"MAX": "GREATEST", "MIN": "LEAST"}
_TXN_WORDS = {"BEGIN", "COMMIT", "END", "ROLLBACK"}
_NOOP_WORDS = {"VACUUM", "ANALYZE", "REINDEX", "DETACH", "ATTACH"}


@functools.lru_cache(maxsize=8192)
def _translate_cached(sql: str, catalog_key: int, catalog: "_FrozenCatalog") -> Translation:
    return _Translator(sql, catalog.catalog).run()


@dataclass(frozen=True)
class _FrozenCatalog:
    """Hashable wrapper so the LRU cache keys on the catalog's identity + version."""

    catalog: Catalog

    def __hash__(self) -> int:
        return id(self.catalog)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _FrozenCatalog) and other.catalog is self.catalog


def translate(sql: str, catalog: Catalog = EMPTY_CATALOG) -> Translation:
    """Translate one SQLite statement (cached per text and catalog version)."""
    return _translate_cached(sql, catalog.version, _FrozenCatalog(catalog))


def _find_matching(toks: list[Tok], open_idx: int) -> int:
    depth = 0
    for k in range(open_idx, len(toks)):
        t = toks[k]
        if t.text == "(" and t.kind == PUNCT:
            depth += 1
        elif t.text == ")" and t.kind == PUNCT:
            depth -= 1
            if depth == 0:
                return k
    raise TranslationError("unbalanced parentheses")


class _Translator:
    def __init__(self, sql: str, catalog: Catalog) -> None:
        self.sql = sql
        self.catalog = catalog
        self.toks = tokenize(sql)
        self.param_order: list[int] = []
        self.reordered = False
        self._quote_words = {c.upper() for names in catalog.columns.values() for c in names
                             if c.upper() in _PG_RESERVED and c.upper() not in _SQLITE_RESERVED}
        self.typed_params: list[int] = []
        self.typed_names: list[str] = []
        self.numbered = False
        self.named = False
        self.positional = False

    # -- helpers -------------------------------------------------------------------------------
    def sig(self) -> list[int]:
        return _sig(self.toks)

    def words(self, limit: int = 8) -> list[str]:
        return [self.toks[i].upper or self.toks[i].text for i in self.sig()[:limit]]

    def emit(self, toks: Optional[Iterable[Tok]] = None) -> str:
        return "".join(t.text for t in (self.toks if toks is None else toks))

    # -- entry ---------------------------------------------------------------------------------
    def run(self) -> Translation:
        w = self.words(6)
        if not w:
            return Translation("noop")
        head = w[0]
        if head == "PRAGMA":
            return self._pragma()
        sp = re.fullmatch(r"\s*(SAVEPOINT|RELEASE(?:\s+SAVEPOINT)?|ROLLBACK(?:\s+TRANSACTION)?\s+TO(?:\s+SAVEPOINT)?)\s+"
                          r"(\"(?:[^\"]|\"\")+\"|[A-Za-z_][\w$]*)\s*;?\s*", self.sql, re.I | re.S)
        if sp:
            op = sp.group(1).split()[0].upper()
            return Translation("savepoint", text=_unquote(sp.group(2)), pragma=(op,))
        if head in _TXN_WORDS and (head != "END" or len(w) == 1 or w[1] in ("TRANSACTION", ";")):
            if head == "BEGIN":
                return Translation("begin", text=" ".join(w[1:2]).upper())
            return Translation("commit" if head in ("COMMIT", "END") else "rollback") if not (
                head == "ROLLBACK" and len(w) > 1 and w[1] in ("TO",)) else self._plain()
        if head == "VACUUM" and "INTO" in w[1:3]:
            # VACUUM [schema] INTO 'file' | ?: the facade writes a SQLite snapshot (snapshot.py)
            m = re.search(r"\bINTO\s+(\?|'((?:[^']|'')*)')\s*;?\s*$", self.sql, re.I | re.S)
            if m is None:
                raise sqlite3.OperationalError("unsupported VACUUM INTO target")
            return Translation("vacuum_into", text=None if m.group(1) == "?" else m.group(2).replace("''", "'"))
        if head in _NOOP_WORDS:
            return Translation("noop")
        if head == "SELECT" and re.fullmatch(r"\s*SELECT\s+(total_)?changes\(\s*\)\s*;?\s*", self.sql, re.I):
            return Translation("changes", text="total" if "total" in self.sql.lower() else "")
        if head == "CREATE":
            rest = [x for x in w[1:5] if x not in ("TEMP", "TEMPORARY", "UNIQUE", "VIRTUAL")]
            obj = rest[0] if rest else ""
            if obj == "TABLE":
                return self._create_table()
            if obj == "TRIGGER":
                return self._create_trigger()
            if obj in ("INDEX", "VIEW"):
                return self._ddl_expr(obj)
        if head == "DROP" and len(w) > 1 and w[1] == "TRIGGER":
            return self._drop_trigger()
        if head == "DROP" and len(w) > 1 and w[1] in ("TABLE", "INDEX", "VIEW"):
            return self._ddl_expr("DROP")
        if head == "ALTER":
            return self._alter()
        return self._plain()

    # -- DML / queries -------------------------------------------------------------------------
    def _plain(self) -> Translation:
        w = self.words(3)
        is_select = w[0] in ("SELECT", "WITH", "VALUES") if w else False
        alias = ""
        if w and w[0] in ("INSERT", "REPLACE") and not re.search(r"\bRETURNING\b", self._sig_text(), re.I):
            alias = self.catalog.rowid_alias(self._insert_target() or "") or ""
        if w and w[0] in ("INSERT", "REPLACE", "UPDATE"):
            self._text_affinity()
        self._rewrite_insert_or()
        self._structural()
        self._coerce_boolean_operands()
        self._rewrite_calls()
        self._boolean_literals()
        if w and w[0] == "INSERT":
            self._qualify_upsert_columns()
        self._rewrite_common()
        if is_select:
            self._order_groups() or self._scan_order()
        text = self._finish_params()
        if alias:
            text = text.rstrip().rstrip(";").rstrip() + f" RETURNING {_ident(alias)}"
        if w and w[0] == "WITH" and re.search(r"\b(INSERT|UPDATE|DELETE)\b", self._sig_text(), re.I):
            is_select = bool(re.search(r"\)\s*SELECT\b[^)]*$", self._sig_text(), re.I | re.S))
        return Translation("sql", text=text, param_order=tuple(self.param_order) if (self.numbered or self.reordered) else None,
                           named=self.named, returns_rowid=bool(alias), returns_rowid_column=alias,
                           is_select=is_select, typed_params=tuple(self.typed_params),
                           typed_names=tuple(self.typed_names))

    def _sig_text(self) -> str:
        return " ".join(self.toks[i].text for i in self.sig() if self.toks[i].kind not in (STR,))

    def _insert_target(self) -> Optional[str]:
        s = self.sig()
        for k, i in enumerate(s):
            if self.toks[i].upper == "INTO" and k + 1 < len(s):
                table = _unquote(self.toks[s[k + 1]].text)
                if k + 3 < len(s) and self.toks[s[k + 2]].text == ".":
                    table = _unquote(self.toks[s[k + 3]].text)
                return table.lower()
        return None

    def _table_aliases(self) -> dict[str, str]:
        """``alias -> table`` (a table names itself) for every table after FROM / JOIN / UPDATE / INTO."""
        out: dict[str, str] = {}
        s = self.sig()
        for k, i in enumerate(s):
            if self.toks[i].upper not in ("FROM", "JOIN", "UPDATE", "INTO") or k + 1 >= len(s):
                continue
            t = self.toks[s[k + 1]]
            if t.kind not in (WORD, QIDENT) or t.upper in ("SELECT", "OR"):
                continue
            table = _unquote(t.text).lower()
            out[table] = table
            j = k + 2
            if j < len(s) and self.toks[s[j]].upper == "AS":
                j += 1
            if j < len(s) and self.toks[s[j]].kind in (WORD, QIDENT) and self.toks[s[j]].upper not in _CLAUSE_WORDS:
                out[_unquote(self.toks[s[j]].text).lower()] = table
        return out

    def _rowid_for(self, qualifier: Optional[str]) -> str:
        """What ``rowid`` means here: the table's INTEGER PRIMARY KEY column, else postgres ``ctid``."""
        aliases = self._table_aliases()
        if qualifier is not None:
            table = aliases.get(qualifier.lower(), qualifier.lower())
        else:
            tables = set(aliases.values())
            table = next(iter(tables)) if len(tables) == 1 else ""
        col = self.catalog.rowid_alias(table) if table else None
        return _ident(col) if col else "ctid"

    def _rewrite_insert_or(self) -> None:
        s = self.sig()
        if len(s) < 2:
            return
        t0 = self.toks[s[0]]
        if t0.upper == "REPLACE":  # REPLACE INTO t ...
            t0.text = "INSERT"
            self._append_upsert(replace=True)
            return
        if t0.upper not in ("INSERT", "UPDATE"):
            return
        if self.toks[s[1]].upper != "OR" or len(s) < 3:
            return
        mode = self.toks[s[2]].upper
        # drop "OR <mode>"
        for i in range(s[1], s[2] + 1):
            self.toks[i].text = ""
        if t0.upper == "UPDATE":
            return
        if mode == "IGNORE":
            self._append_upsert(replace=False)
        elif mode == "REPLACE":
            self._append_upsert(replace=True)

    def _append_upsert(self, *, replace: bool) -> None:
        s = self.sig()
        # target table + optional column list
        k = next(n for n, i in enumerate(s) if self.toks[i].upper == "INTO")
        table_tok = self.toks[s[k + 1]]
        table = _unquote(table_tok.text)
        j = k + 2
        if j < len(s) and self.toks[s[j]].text == ".":
            table = _unquote(self.toks[s[j + 1]].text); j += 2
        cols: list[str] = []
        if j < len(s) and self.toks[s[j]].text == "(":
            end = _find_matching(self.toks, s[j])
            cols = [_unquote(self.toks[i].text) for i in range(s[j] + 1, end)
                    if self.toks[i].kind in (WORD, QIDENT)]
        # where to insert the clause: before a top-level RETURNING, else at the end
        insert_at = len(self.toks)
        depth = 0
        for i, t in enumerate(self.toks):
            if t.text == "(":
                depth += 1
            elif t.text == ")":
                depth -= 1
            elif depth == 0 and t.upper == "RETURNING":
                insert_at = i
                break
        while insert_at > 0 and (self.toks[insert_at - 1].kind in (WS, COMMENT) or self.toks[insert_at - 1].text == ";"):
            insert_at -= 1
        if not replace:
            clause = " ON CONFLICT DO NOTHING "
        else:
            pk = self.catalog.pk(table)
            if not pk:
                raise TranslationError(f"INSERT OR REPLACE into {table!r}: no primary key in catalog")
            all_cols = self.catalog.columns.get(table.lower(), ())
            if not cols:
                cols = list(all_cols)
            pk_lower = {p.lower() for p in pk}
            listed = {c.lower() for c in cols}
            updates = [f"{_ident(c)} = EXCLUDED.{_ident(c)}" for c in cols if c.lower() not in pk_lower]
            # REPLACE deletes the old row: a column the statement does not name goes back to its default.
            updates += [f"{_ident(c)} = DEFAULT" for c in all_cols if c.lower() not in listed and c.lower() not in pk_lower]
            target = ", ".join(_ident(c) for c in pk)
            if updates:
                sets = ", ".join(updates)
                clause = f" ON CONFLICT ({target}) DO UPDATE SET {sets} "
            else:
                clause = f" ON CONFLICT ({target}) DO NOTHING "
        self.toks[insert_at:insert_at] = [Tok(WS, clause)]

    def _split_args(self, open_idx: int, close_idx: int) -> list[list[Tok]]:
        args, cur, depth = [], [], 0
        for t in self.toks[open_idx + 1:close_idx]:
            if t.text == "(" and t.kind == PUNCT:
                depth += 1
            elif t.text == ")" and t.kind == PUNCT:
                depth -= 1
            if t.text == "," and t.kind == PUNCT and depth == 0:
                args.append(cur); cur = []
                continue
            cur.append(t)
        if cur or args:
            args.append(cur)
        return args

    @staticmethod
    def _strip(arg: list[Tok]) -> list[Tok]:
        sig = [i for i, t in enumerate(arg) if t.kind not in (WS, COMMENT)]
        return arg[sig[0]:sig[-1] + 1] if sig else []

    def _json_value(self, arg: list[Tok]) -> list[Tok]:
        """One argument SQLite's JSON functions store as a JSON value: a bare parameter binds with its Python type,
        a JSON-typed expression stays JSON, anything else goes through ``jv`` (its SQL type decides)."""
        a = self._strip(arg)
        if len(a) == 1 and a[0].kind == PARAM:
            a[0].typed = True
            return _call("jv", [a])
        sig = [t for t in a if t.kind not in (WS, COMMENT)]
        if len(sig) >= 3 and sig[0].kind == WORD and sig[1].text == "(":
            k = a.index(sig[1])
            if _find_matching(a, k) == len(a) - 1:
                name = sig[0].upper
                if name == "JSON_EXTRACT":
                    sig[0].text = "json_extract_jsonb"
                    return a
                if name in _JSON_RESULT_FUNCS:
                    return [Tok(PUNCT, "("), *a, Tok(PUNCT, ")"), Tok(RAW, "::jsonb")]
        return _call("jv", [a])

    def _numeric_json_comparisons(self) -> None:
        """``json_extract(...) = 1`` compares a JSON number in SQLite; postgres' text result cannot meet a
        numeric literal, so such a json_extract reads the number (``json_extract_num``)."""
        toks = self.toks
        s = self.sig()
        ops = {"=", "==", "!=", "<>", "<", ">", "<=", ">="}
        for k, i in enumerate(s):
            t = toks[i]
            if t.kind != WORD or t.upper != "JSON_EXTRACT" or k + 1 >= len(s) or toks[s[k + 1]].text != "(":
                continue
            close = _find_matching(toks, s[k + 1])
            after = [j for j in s if j > close][:3]
            before = [j for j in s if j < i][-2:]
            hit = False
            if after:
                a0 = toks[after[0]]
                rest = [toks[j] for j in after[1:]]
                if a0.text in ops or a0.upper == "IS":
                    if a0.upper == "IS" and rest and rest[0].upper == "NOT":
                        rest = rest[1:]
                    if rest and (rest[0].kind == NUM or (rest[0].text == "-" and len(rest) > 1 and rest[1].kind == NUM)):
                        hit = True
                    elif rest and rest[0].kind == PARAM and a0.text in ("<", ">", "<=", ">="):
                        hit = True
            if before and toks[before[-1]].text in ops and len(before) > 1 and toks[before[-2]].kind == NUM:
                hit = True
            if (after and toks[after[0]].text == "," and len(after) > 1 and toks[after[1]].kind == NUM and
                    len(before) > 1 and toks[before[-1]].text == "(" and toks[before[-2]].upper in ("COALESCE", "IFNULL")):
                hit = True
            if hit:
                t.text = "json_extract_num"

    def _rewrite_calls(self) -> None:
        """Rewrite calls whose postgres form differs in shape (JSON builders, ``iif``), innermost first."""
        self._numeric_json_comparisons()
        i = len(self.toks) - 1
        while i >= 0:
            t = self.toks[i]
            if t.kind == WORD and t.upper in _REWRITTEN_CALLS:
                j = i + 1
                while j < len(self.toks) and self.toks[j].kind in (WS, COMMENT):
                    j += 1
                k = i - 1
                while k >= 0 and self.toks[k].kind in (WS, COMMENT):
                    k -= 1
                if j < len(self.toks) and self.toks[j].text == "(" and not (k >= 0 and self.toks[k].text == ".") and not (
                        t.upper == "CHAR" and k >= 0 and self.toks[k].upper == "AS"):
                    close = _find_matching(self.toks, j)
                    args = self._split_args(j, close)
                    self.toks[i:close + 1] = self._build_call(t.upper, args)
            i -= 1

    def _build_call(self, name: str, args: list[list[Tok]]) -> list[Tok]:
        if name in ("JSON_SET", "JSON_INSERT", "JSON_REPLACE"):
            mode = [Tok(STR, "'" + name[5:].lower() + "'")]
            return _call("json_mutate", [args[0], mode, *(self._json_value(x) for x in args[1:])])
        if name in ("JSON_OBJECT", "JSON_ARRAY"):
            fn = "json_object_v" if name == "JSON_OBJECT" else "json_array_v"
            return _call(fn, [self._json_value(x) for x in args if self._strip(x)])
        if name == "JSON_GROUP_ARRAY":
            return _call("json_group_array", [self._json_value(args[0])])
        if name == "JSON_GROUP_OBJECT":
            return _call("json_group_object", [args[0], self._json_value(args[1])])
        if name == "CHAR":
            out: list[Tok] = [Tok(PUNCT, "(")]
            for n, a in enumerate(args):
                if n:
                    out.append(Tok(OP, "||"))
                out += _call("sqlite_compat.chr", [a])
            out.append(Tok(PUNCT, ")"))
            return out if args else [Tok(STR, "''")]
        # IIF(c, a, b)
        other = args[2] if len(args) > 2 else [Tok(WORD, "NULL")]
        return [Tok(PUNCT, "("), Tok(WORD, "CASE"), Tok(WS, " "), Tok(WORD, "WHEN"), Tok(WS, " "), *args[0],
                Tok(WS, " "), Tok(WORD, "THEN"), Tok(WS, " "), *args[1], Tok(WS, " "), Tok(WORD, "ELSE"), Tok(WS, " "),
                *other, Tok(WS, " "), Tok(WORD, "END"), Tok(PUNCT, ")")]

    def _qualify_upsert_columns(self) -> None:
        """In ``ON CONFLICT ... DO UPDATE SET ... [WHERE ...]`` an unqualified column means the existing row in
        SQLite and is ambiguous in postgres (it could be ``excluded``'s): qualify it with the target table."""
        table = self._insert_target()
        cols = {c.lower() for c in self.catalog.columns.get(table or "", ())}
        if not table or not cols:
            return
        s = self.sig()
        start = None
        for k in range(len(s) - 2):
            if (self.toks[s[k]].upper == "DO" and self.toks[s[k + 1]].upper == "UPDATE"
                    and self.toks[s[k + 2]].upper == "SET"):
                start = k + 3
                break
        if start is None:
            return
        depth = 0
        lhs = True  # at the start of an assignment
        for k in range(start, len(s)):
            t = self.toks[s[k]]
            if t.text == "(" and t.kind == PUNCT:
                depth += 1
            elif t.text == ")" and t.kind == PUNCT:
                depth -= 1
                if depth < 0:
                    break
            elif depth == 0 and t.upper in ("RETURNING", "ON"):
                break
            elif depth == 0 and t.text == ",":
                lhs = True
                continue
            elif depth == 0 and t.upper == "WHERE":
                lhs = False
                continue
            elif depth == 0 and t.text == "=" and lhs:
                lhs = False
                continue
            if lhs or t.kind not in (WORD, QIDENT):
                continue
            prev = self.toks[s[k - 1]] if k > 0 else None
            nxt = self.toks[s[k + 1]] if k + 1 < len(s) else None
            if (prev is not None and prev.text == ".") or (nxt is not None and nxt.text in ("(", ".")):
                continue
            if _unquote(t.text).lower() in cols:
                t.text = f"{_ident(table)}.{_ident(t.text)}"

    # ── structure: ORDER BY null order, empty IN lists, LIMIT ?, LIMIT inside a recursive CTE ──

    def _structural(self) -> None:
        self._order_by_nulls()
        self._drop_recursive_limits()
        toks = self.toks
        s = self.sig()
        n = len(s)
        for k in range(n):
            t = toks[s[k]]
            u = t.upper
            # ? - ? : postgres cannot type an operator between two untyped parameters; bind them typed
            if t.kind == PARAM and (
                    (k + 1 < n and toks[s[k + 1]].text in ("+", "-", "*", "/", "%") and k + 2 < n and toks[s[k + 2]].kind == PARAM) or
                    (k >= 2 and toks[s[k - 1]].text in ("+", "-", "*", "/", "%") and toks[s[k - 2]].kind == PARAM)):
                t.typed = True
            # x IN () -> an empty subquery (IN is false, NOT IN true, as SQLite)
            if u == "IN" and k + 2 < n and toks[s[k + 1]].text == "(" and toks[s[k + 2]].text == ")":
                toks[s[k + 1]].post = "SELECT NULL WHERE false"
            # LIMIT ? : a negative limit means none in SQLite
            if u == "OFFSET" and k + 1 < n and toks[s[k + 1]].kind == PARAM:
                toks[s[k]].post = " sqlite_compat.off("
                toks[s[k + 1]].post = ")" + toks[s[k + 1]].post
            if u == "LIMIT" and k + 1 < n and toks[s[k + 1]].kind == PARAM:
                toks[s[k]].post = " sqlite_compat.lim("
                toks[s[k + 1]].post = ")" + toks[s[k + 1]].post

    def _order_by_nulls(self) -> None:
        """SQLite sorts NULLs first ascending, last descending; postgres the opposite."""
        toks = self.toks
        s = self.sig()
        n = len(s)
        k = 0
        while k < n:
            if toks[s[k]].upper == "ORDER" and k + 1 < n and toks[s[k + 1]].upper == "BY":
                depth = 0
                j = k + 2
                item_has_nulls = False
                while j <= n:
                    t = toks[s[j]] if j < n else None
                    end_item = t is None
                    if t is not None:
                        if t.text == "(" and t.kind == PUNCT:
                            depth += 1
                        elif t.text == ")" and t.kind == PUNCT:
                            if depth == 0:
                                end_item = True
                            else:
                                depth -= 1
                        elif depth == 0 and (t.text in (",", ";") or t.upper in (
                                "LIMIT", "OFFSET", "UNION", "EXCEPT", "INTERSECT", "RETURNING", "ROWS", "RANGE",
                                "GROUPS", "WINDOW", "FETCH", "FOR")):
                            end_item = True
                        elif depth == 0 and t.upper == "NULLS":
                            item_has_nulls = True
                    if end_item:
                        last = toks[s[j - 1]]
                        if not item_has_nulls and j - 1 > k + 1:
                            suffix = " NULLS LAST" if last.upper == "DESC" else " NULLS FIRST"
                            last.post += suffix
                        item_has_nulls = False
                        if t is None or t.text != ",":
                            break
                    j += 1
                k = j
            k += 1

    def _drop_recursive_limits(self) -> None:
        """SQLite bounds a recursive CTE with ``LIMIT`` (the walk stops after that many rows, in its FIFO = breadth
        first order); postgres refuses LIMIT there. ``_bound_recursion`` rebuilds the bound; a CTE it cannot
        rebuild loses it (its parameter is skipped): a UNION recursion terminates on its own."""
        toks = self.toks
        s = self.sig()
        if len(s) < 2 or toks[s[0]].upper != "WITH" or toks[s[1]].upper != "RECURSIVE":
            return
        n = len(s)
        k = 2
        while k < n:
            t = toks[s[k]]
            if t.kind in (WORD, QIDENT) and k + 1 < n:
                name = _unquote(t.text).lower()
                j = k + 1
                if toks[s[j]].text == "(":
                    close_cols = _find_matching(toks, s[j])
                    j = next((x for x in range(j, n) if s[x] > close_cols), n)
                if j < n and toks[s[j]].upper == "AS" and j + 1 < n and toks[s[j + 1]].text == "(":
                    open_i = s[j + 1]
                    close_i = _find_matching(toks, open_i)
                    body = [x for x in range(j + 2, n) if s[x] < close_i]
                    self_ref = any(_unquote(toks[s[x]].text).lower() == name for x in body if toks[s[x]].kind in (WORD, QIDENT))
                    if self_ref:
                        self._collate_anchor(s, body)
                        depth = 0
                        for x in body:
                            bt = toks[s[x]]
                            if bt.text == "(" and bt.kind == PUNCT:
                                depth += 1
                            elif bt.text == ")" and bt.kind == PUNCT:
                                depth -= 1
                            elif depth == 0 and bt.upper == "LIMIT":
                                if self._bound_recursion(s, k, j, body, body.index(x), close_i):
                                    break
                                for y in body[body.index(x):]:
                                    toks[s[y]].text = ""
                                    toks[s[y]].cast = ""
                                self.reordered = True
                                break
                    k = next((x for x in range(j + 1, n) if s[x] > close_i), n)
                    continue
            k += 1

    _NOT_ALIAS = frozenset({"JOIN", "INNER", "LEFT", "RIGHT", "FULL", "CROSS", "NATURAL", "WHERE", "ON", "USING",
                            "GROUP", "ORDER", "LIMIT", "UNION", "EXCEPT", "INTERSECT", "WINDOW", "HAVING", "AS"})

    def _bound_recursion(self, s: list[int], name_k: int, as_k: int, body: list[int], limit_at: int,
                         close_i: int) -> bool:
        """``name(cols) AS (anchor UNION [ALL] step LIMIT n)`` ->
        ``name__kacrm_all(cols, kacrm_d) AS (anchor+0 UNION step+depth WHERE depth < n), name__kacrm_lim(n) AS
        (SELECT n), name(cols) AS (the first n rows by depth)``: the rows SQLite's breadth-first walk yields before
        its LIMIT (a row past depth n-1 can never be among the first n). False when the CTE has another shape."""
        toks = self.toks
        cols_open = s[name_k + 1] if toks[s[name_k + 1]].text == "(" else None
        if cols_open is None:
            return False
        lim_tok = toks[s[body[limit_at]]]
        if limit_at + 2 != len(body) or toks[s[body[limit_at + 1]]].kind not in (PARAM, NUM):
            return False  # LIMIT n OFFSET m, LIMIT -1, an expression: leave it
        cols_close = _find_matching(toks, cols_open)
        col_idx = [i for i in range(cols_open + 1, cols_close) if toks[i].kind in (WORD, QIDENT)]
        if not col_idx:
            return False
        # top-level compound operators of the body (before LIMIT); the last one starts the recursive step
        depth = 0
        unions: list[int] = []
        froms: list[int] = []
        wheres: list[int] = []
        for x in body[:limit_at]:
            t = toks[s[x]]
            if t.kind == PUNCT and t.text == "(":
                depth += 1
            elif t.kind == PUNCT and t.text == ")":
                depth -= 1
            elif depth == 0:
                if t.upper in ("UNION", "EXCEPT", "INTERSECT"):
                    if t.upper != "UNION":
                        return False
                    unions.append(x)
                elif t.upper == "FROM":
                    froms.append(x)
                elif t.upper == "WHERE":
                    wheres.append(x)
                elif t.upper in ("ORDER", "GROUP", "HAVING", "WINDOW"):
                    return False
        if not unions:
            return False
        last_union = unions[-1]
        union_all = toks[s[last_union + 1]].upper == "ALL"
        step_start = last_union + (2 if union_all else 1)
        name = _unquote(toks[s[name_k]].text).lower()
        all_name, lim_name = f"{name}__kacrm_all", f"{name}__kacrm_lim"
        # the self reference in the step, and what qualifies its columns
        ref = next((x for x in body[:limit_at] if x >= step_start and toks[s[x]].kind in (WORD, QIDENT)
                    and _unquote(toks[s[x]].text).lower() == name), None)
        if ref is None:
            return False
        qual = all_name
        nx = ref + 1
        if nx < len(s) and toks[s[nx]].upper == "AS":
            nx += 1
        if nx < len(s) and toks[s[nx]].kind in (WORD, QIDENT) and toks[s[nx]].upper not in self._NOT_ALIAS:
            qual = _ident(toks[s[nx]].text)
        step_from = next((x for x in froms if x > step_start), None)
        if step_from is None:
            return False
        step_where = next((x for x in wheres if x > step_from), None)
        # anchor selects: each gets depth 0 before its FROM (or before the UNION that ends it)
        segments = [body[0]] + [u + (2 if toks[s[u + 1]].upper == "ALL" else 1) for u in unions]
        ends = unions + [None]
        for seg_start, seg_end in list(zip(segments, ends))[:-1]:
            seg_from = next((x for x in froms if seg_start <= x < seg_end), None)
            before = (seg_from if seg_from is not None else seg_end) - 1
            toks[s[before]].post += ", 0"
        cols_text = ", ".join(_ident(toks[i].text) for i in col_idx)
        bound = f"COALESCE((SELECT kacrm_n FROM {lim_name}), 9223372036854775807)"
        toks[s[name_k]].text = _ident(all_name)
        toks[cols_close - 1 if toks[cols_close - 1].kind != WS else col_idx[-1]].post += ", kacrm_d"
        toks[s[ref]].text = _ident(all_name)
        toks[s[step_from - 1]].post += f", {qual}.kacrm_d + 1"
        last_step = body[limit_at - 1]
        if step_where is not None:
            toks[s[step_where + 1]].pre = "(" + toks[s[step_where + 1]].pre
            toks[s[last_step]].post += f") AND {qual}.kacrm_d + 1 < {bound}"
        else:
            toks[s[last_step]].post += f" WHERE {qual}.kacrm_d + 1 < {bound}"
        lim_tok.text = f"), {lim_name}(kacrm_n) AS (SELECT"
        lim_val = toks[s[body[limit_at + 1]]]
        if lim_val.kind == PARAM:  # a negative limit is none (NULL: no bound, LIMIT NULL is all rows)
            lim_val.pre = "sqlite_compat.lim(" + lim_val.pre
            lim_val.post = ")" + lim_val.post
        if union_all:
            final = f"SELECT {cols_text} FROM {all_name}"
        else:
            final = (f"SELECT {cols_text} FROM (SELECT {cols_text}, min(kacrm_d) AS kacrm_d FROM {all_name} "
                     f"GROUP BY {cols_text}) kacrm_walk")
        toks[close_i].post += (f", {_ident(name)}({cols_text}) AS ({final} ORDER BY kacrm_d "
                               f"LIMIT (SELECT kacrm_n FROM {lim_name}))")
        return True

    def _text_affinity(self) -> None:
        """A value stored in a TEXT-affinity column becomes text the way SQLite renders it (a REAL as ``%!.15g``:
        ``1.0e+20``, ``Inf``, ``0.0``): a bare parameter assigned to such a column goes through
        ``sqlite_compat.as_text``."""
        toks = self.toks
        s = self.sig()
        n = len(s)
        words = [toks[i].upper for i in s]
        table = None
        if words and words[0] in ("INSERT", "REPLACE"):
            table = self._insert_target()
        elif words and words[0] == "UPDATE":
            k = 1
            while k < n and words[k] in ("OR", "ROLLBACK", "ABORT", "REPLACE", "FAIL", "IGNORE"):
                k += 1
            if k < n:
                table = _unquote(toks[s[k]].text)
        if not table:
            return
        text_cols = self.catalog.text_columns.get(table.lower())
        if not text_cols:
            return

        def wrap(i: int) -> None:
            t = toks[s[i]]
            if t.kind == PARAM and not t.pre.endswith("as_text("):
                t.pre = "sqlite_compat.as_text(" + t.pre
                t.post = t.post + ")"

        # INSERT INTO t (c1, c2, ...) VALUES (v1, v2, ...), (...)
        if words[0] in ("INSERT", "REPLACE"):
            try:
                k = next(i for i in range(n) if toks[s[i]].text == "(")
            except StopIteration:
                k = -1
            if k > 0 and words[k - 1] != "VALUES":
                close = _find_matching(toks, s[k])
                cols = [_unquote(toks[s[i]].text).lower() for i in range(k + 1, n)
                        if s[i] < close and toks[s[i]].kind in (WORD, QIDENT)]
                after = [i for i in range(n) if s[i] > close]
                if after and words[after[0]] == "VALUES":
                    i = after[0] + 1
                    while i < n and toks[s[i]].text == "(":
                        row_close = _find_matching(toks, s[i])
                        pos, depth, item = 0, 0, []
                        j = i + 1
                        while j < n and s[j] < row_close:
                            t = toks[s[j]]
                            if t.kind == PUNCT and t.text == "(":
                                depth += 1
                            elif t.kind == PUNCT and t.text == ")":
                                depth -= 1
                            if depth == 0 and t.text == ",":
                                if len(item) == 1 and pos < len(cols) and cols[pos] in text_cols:
                                    wrap(item[0])
                                pos += 1
                                item = []
                            else:
                                item.append(j)
                            j += 1
                        if len(item) == 1 and pos < len(cols) and cols[pos] in text_cols:
                            wrap(item[0])
                        i = next((x for x in range(i, n) if s[x] > row_close), n)
                        if i < n and toks[s[i]].text == ",":
                            i += 1
                        else:
                            break
        # ... SET c = ?, d = ? (UPDATE, or an upsert's DO UPDATE)
        for k in range(n):
            if words[k] != "SET":
                continue
            depth = 0
            j = k + 1
            while j < n:
                t = toks[s[j]]
                if t.kind == PUNCT and t.text == "(":
                    depth += 1
                elif t.kind == PUNCT and t.text == ")":
                    if depth == 0:
                        break
                    depth -= 1
                if depth == 0 and words[j] in ("WHERE", "FROM", "RETURNING", "ON"):
                    break
                if depth == 0 and t.kind in (WORD, QIDENT) and j + 2 < n and toks[s[j + 1]].text == "=" and \
                        (j == k + 1 or toks[s[j - 1]].text == ","):
                    col = _unquote(t.text).lower()
                    nxt = j + 3
                    end_ok = nxt >= n or toks[s[nxt]].text in (",", ")") or words[nxt] in ("WHERE", "FROM", "RETURNING")
                    if col in text_cols and end_ok:
                        wrap(j + 2)
                j += 1

    def _collate_anchor(self, s: list[int], body: list[int]) -> None:
        """Text columns are ``COLLATE "C"`` (SQLite compares bytes); a recursive CTE whose anchor selects a bare
        parameter or string literal (collation "default") must match the recursive term, so it is marked "C"."""
        toks = self.toks
        if not body or toks[s[body[0]]].upper != "SELECT":
            return
        depth = 0
        item: list[int] = []
        items: list[list[int]] = []
        for x in body[1:]:
            t = toks[s[x]]
            if t.kind == PUNCT and t.text == "(":
                depth += 1
            elif t.kind == PUNCT and t.text == ")":
                depth -= 1
            if depth == 0 and (t.upper in ("FROM", "WHERE", "UNION", "GROUP", "ORDER", "LIMIT") or t.text == ","):
                items.append(item)
                item = []
                if t.text != ",":
                    break
                continue
            item.append(x)
        else:
            items.append(item)
        for it in items:
            if len(it) == 1 and toks[s[it[0]]].kind in (PARAM, STR):
                tok = toks[s[it[0]]]
                if tok.kind == PARAM:
                    tok.cast = (tok.cast or "::text")
                tok.post += ' COLLATE "C"'

    def _boolean_literals(self) -> None:
        """A CASE / COALESCE mixing a condition with a 0 / 1 literal (SQLite's booleans are integers): the literal
        becomes false / true so postgres can unify the branch types."""
        toks = self.toks
        s = self.sig()
        n = len(s)

        def is_predicate(idxs: list[int]) -> bool:
            depth = 0
            for x in idxs:
                t = toks[s[x]]
                if t.text == "(" and t.kind == PUNCT:
                    depth += 1
                elif t.text == ")" and t.kind == PUNCT:
                    depth -= 1
                elif depth == 0 and (t.text in ("=", "==", "!=", "<>", "<", ">", "<=", ">=") or t.upper in (
                        "IS", "IN", "LIKE", "ILIKE", "GLOB", "EXISTS", "BETWEEN", "NOT", "AND", "OR", "~#", "!~#",
                        "IS NOT DISTINCT FROM", "IS DISTINCT FROM") or t.pre.startswith("truthy(")):
                    return True
            return False

        def flip(idxs: list[int]) -> None:
            if len(idxs) == 1 and toks[s[idxs[0]]].kind == NUM and toks[s[idxs[0]]].text in ("0", "1"):
                toks[s[idxs[0]]].text = "true" if toks[s[idxs[0]]].text == "1" else "false"

        def flipped_call(idxs: list[int]) -> bool:
            """A COALESCE/IFNULL whose arguments were already made boolean."""
            if len(idxs) < 3 or toks[s[idxs[0]]].upper not in ("COALESCE", "IFNULL") or toks[s[idxs[1]]].text != "(":
                return False
            return any(toks[s[x]].text in ("true", "false") for x in idxs[2:])

        order = [k for k in range(n) if toks[s[k]].upper in ("COALESCE", "IFNULL")] + \
            sorted((k for k in range(n) if toks[s[k]].upper == "CASE"), reverse=True)
        for k in order:
            t = toks[s[k]]
            if t.upper == "CASE":
                # collect THEN / ELSE branches at this CASE's depth
                depth = 0
                branches: list[list[int]] = []
                cur: Optional[list[int]] = None
                for x in range(k + 1, n):
                    bt = toks[s[x]]
                    if bt.upper == "CASE":
                        depth += 1
                    elif bt.upper == "END":
                        if depth == 0:
                            if cur is not None:
                                branches.append(cur)
                            break
                        depth -= 1
                    if depth == 0 and bt.upper in ("THEN", "ELSE", "WHEN"):
                        if cur is not None:
                            branches.append(cur)
                        cur = [] if bt.upper in ("THEN", "ELSE") else None
                        continue
                    if cur is not None:
                        cur.append(x)
                if any(is_predicate(b) or flipped_call(b) for b in branches):
                    for b in branches:
                        flip(b)
            elif t.upper in ("COALESCE", "IFNULL") and k + 1 < n and toks[s[k + 1]].text == "(":
                close = _find_matching(toks, s[k + 1])
                args: list[list[int]] = [[]]
                depth = 0
                for x in range(k + 2, n):
                    if s[x] >= close:
                        break
                    bt = toks[s[x]]
                    if bt.text == "(" and bt.kind == PUNCT:
                        depth += 1
                    elif bt.text == ")" and bt.kind == PUNCT:
                        depth -= 1
                    if depth == 0 and bt.text == ",":
                        args.append([])
                        continue
                    args[-1].append(x)
                def unwrap(a: list[int]) -> list[int]:
                    while len(a) >= 2 and toks[s[a[0]]].text == "(" and toks[s[a[-1]]].text == ")" and \
                            _find_matching(toks, s[a[0]]) == s[a[-1]]:
                        a = a[1:-1]
                    return a
                if any(is_predicate(unwrap(a)) for a in args):
                    for a in args:
                        flip(a)

    def _coerce_boolean_operands(self) -> None:
        """SQLite takes any value as a condition (``WHERE active``, ``... AND json_extract(m, '$.x')``); postgres
        wants a boolean. A whole condition operand that is a column or a value-returning call goes through
        ``truthy`` (SQLite's numeric truth). ``CROSS JOIN t ON ...`` (SQLite reads it as a join) loses CROSS."""
        toks = self.toks
        s = self.sig()
        cols = self._known_columns()
        n = len(s)
        between_depth: list[int] = []
        depth = 0
        k = 0
        while k < n:
            t = toks[s[k]]
            if t.kind == PUNCT and t.text == "(":
                depth += 1
            elif t.kind == PUNCT and t.text == ")":
                depth -= 1
            u = t.upper
            if u == "BETWEEN":
                between_depth.append(depth)
            if u == "CROSS" and k + 1 < n and toks[s[k + 1]].upper == "JOIN":
                d = 0
                for j in range(k + 2, n):
                    tj = toks[s[j]]
                    if tj.text == "(" and tj.kind == PUNCT:
                        d += 1
                    elif tj.text == ")" and tj.kind == PUNCT:
                        if d == 0:
                            break
                        d -= 1
                    elif d == 0 and tj.upper == "ON":
                        t.text = ""
                        break
                    elif d == 0 and tj.upper in ("INDEXED", "BY", "NOT"):  # INDEXED BY / NOT INDEXED hints
                        continue
                    elif d == 0 and tj.upper in _CLAUSE_WORDS and tj.upper not in ("AS",):
                        break
            paren_operand = (t.kind == PUNCT and t.text == "(" and k + 1 < n and toks[s[k + 1]].kind in (WORD, QIDENT)
                             and (lambda e: e is not None and e < n and toks[s[e]].upper in ("AND", "OR"))(self._operand_end(s, k + 1)))
            if paren_operand:
                start = k + 1
                end = self._operand_end(s, start)
                if self._is_value_operand(s, start, end, cols):
                    toks[s[start]].pre = "truthy(" + toks[s[start]].pre
                    toks[s[end - 1]].post += ")"
                    k = start + 1
                    continue
            if u in ("WHERE", "AND", "OR", "NOT", "WHEN", "HAVING") and t.kind == WORD:
                if u == "NOT" and k > 0 and toks[s[k - 1]].upper == "IS":
                    k += 1
                    continue
                if u == "AND" and between_depth and between_depth[-1] == depth:
                    between_depth.pop()
                    k += 1
                    continue
                start = k + 1
                end = self._operand_end(s, start)
                if end is not None and self._is_value_operand(s, start, end, cols):
                    toks[s[start]].pre = "truthy(" + toks[s[start]].pre
                    toks[s[end - 1]].post += ")"
                    k = start + 1
                    continue
            k += 1

    _BOOL_FUNCS = frozenset({"JSON_EXTRACT", "INSTR", "LENGTH", "JSON_ARRAY_LENGTH", "COALESCE", "IFNULL", "NULLIF",
                             "SUBSTR", "JSON_TYPE", "ABS", "TRIM", "LOWER", "UPPER"})
    _OPERAND_END = frozenset({"AND", "OR", "THEN", "ORDER", "GROUP", "LIMIT", "HAVING", "WINDOW", "UNION", "EXCEPT",
                              "INTERSECT", "RETURNING", "ELSE", "END", "OFFSET", "DO", "ON"})

    def _operand_end(self, s: list[int], start: int) -> Optional[int]:
        """The sig index just past one condition operand starting at ``start`` (None when it runs into an
        operator, i.e. it is not a bare value)."""
        toks = self.toks
        k = start
        if k >= len(s):
            return None
        t = toks[s[k]]
        if t.kind not in (WORD, QIDENT):
            return None
        k += 1
        if k + 1 < len(s) and toks[s[k]].text == "." and toks[s[k + 1]].kind in (WORD, QIDENT):
            k += 2
        elif k < len(s) and toks[s[k]].text == "(" and toks[s[k]].kind == PUNCT:
            close = _find_matching(toks, s[k])
            k = next((j for j in range(k, len(s)) if s[j] > close), len(s))
        if k >= len(s):
            return k
        nxt = toks[s[k]]
        if nxt.upper in self._OPERAND_END or nxt.text in (")", ";", ","):
            return k
        return None

    def _is_value_operand(self, s: list[int], start: int, end: int, cols: set[str]) -> bool:
        toks = self.toks
        first = toks[s[start]]
        if first.upper in _SQL_KEYWORDS:
            return False
        if end - start == 1:
            return _unquote(first.text).lower() in cols
        if end - start == 3 and toks[s[start + 1]].text == ".":
            return _unquote(toks[s[start + 2]].text).lower() in cols
        return first.kind == WORD and first.upper in self._BOOL_FUNCS and toks[s[start + 1]].text == "("

    def _known_columns(self) -> set[str]:
        out: set[str] = set()
        for names in self.catalog.columns.values():
            out.update(c.lower() for c in names)
        return out

    def _rewrite_common(self, *, ddl: bool = False) -> None:
        toks = self.toks
        s = self.sig()
        drop: set[int] = set()
        for pos, i in enumerate(s):
            t = toks[i]
            nxt = toks[s[pos + 1]] if pos + 1 < len(s) else None
            nxt2 = toks[s[pos + 2]] if pos + 2 < len(s) else None
            prev = toks[s[pos - 1]] if pos > 0 else None
            if t.kind == QIDENT:
                t.text = _ident(t.text)
                continue
            if t.kind == BLOB:
                t.text = _blob_literal(t.text[2:-1])
                continue
            if t.kind == PARAM and nxt is not None and nxt.upper == "IS" and nxt2 is not None and (
                    nxt2.upper == "NULL" or (nxt2.upper == "NOT" and pos + 3 < len(s) and toks[s[pos + 3]].upper == "NULL")):
                t.cast = "::text"
                continue
            if t.kind != WORD:
                continue
            u = t.upper
            if u in self._quote_words and not (nxt is not None and nxt.text == "("):
                t.text = '"' + t.text.lower() + '"'
                continue
            prev_is_dot = prev is not None and prev.text == "."
            if prev_is_dot:
                if u in ("_ROWID_", "OID", "ROWID") and not ddl:
                    qual = toks[s[pos - 2]].text if pos >= 2 else None
                    t.text = self._rowid_for(_unquote(qual) if qual else None)
                continue
            if u == "IS" and nxt is not None:
                if nxt.upper == "NOT":
                    if nxt2 is not None and nxt2.upper not in ("NULL", "TRUE", "FALSE", "UNKNOWN", "DISTINCT"):
                        t.text = "IS DISTINCT FROM"; toks[s[pos + 1]].text = ""
                        self._squash_ws_after(i)
                elif nxt.upper not in ("NULL", "TRUE", "FALSE", "UNKNOWN", "DISTINCT"):
                    t.text = "IS NOT DISTINCT FROM"
            elif u == "LENGTH" and nxt is not None and nxt.text == "(" and not prev_is_dot:
                t.text = "sqlite_compat.length"  # characters before the first NUL, bytes of a blob
            elif u in ("LOWER", "UPPER") and nxt is not None and nxt.text == "(" and not prev_is_dot:
                t.text = f"sqlite_compat.{t.text.lower()}"  # SQLite folds ASCII only
            elif u == "GLOB":
                if prev is not None and prev.upper == "NOT":
                    prev.text = ""; t.text = "!~#"
                else:
                    t.text = "~#"
            elif u == "REGEXP":
                if prev is not None and prev.upper == "NOT":
                    prev.text = ""; t.text = "!~"
                else:
                    t.text = "~"
            elif u in ("INDEXED", "NOT") and nxt is not None and (
                    (u == "INDEXED" and nxt.upper == "BY") or (u == "NOT" and nxt.upper == "INDEXED")):
                if u == "INDEXED":  # INDEXED BY name
                    drop.update({i, s[pos + 1], s[pos + 2]})
                else:  # NOT INDEXED
                    drop.update({i, s[pos + 1]})
            elif u in _SCALAR_MINMAX and nxt is not None and nxt.text == "(":
                end = _find_matching(toks, s[pos + 1])
                if self._has_top_level_comma(s[pos + 1], end):
                    t.text = _SCALAR_MINMAX[u]
            elif u in ("_ROWID_", "OID", "ROWID") and not ddl and not (nxt is not None and nxt.text == "("):
                t.text = self._rowid_for(None)
            elif u == "IFNULL" and nxt is not None and nxt.text == "(":
                t.text = "coalesce"
            elif u == "JSON" and nxt is not None and nxt.text == "(" and not prev_is_dot:
                t.text = "sqlite_compat.json"  # postgres 16+ parses JSON(...) as its own SQL/JSON constructor
            elif u == "LAST_INSERT_ROWID" and nxt is not None and nxt.text == "(":
                t.text = "lastval"
            elif u == "LIMIT" and nxt is not None and nxt.text == "-" and nxt2 is not None and nxt2.text == "1":
                toks[s[pos + 1]].text = ""; toks[s[pos + 2]].text = "ALL"
            elif u == "CAST" and nxt is not None and nxt.text == "(":
                end = _find_matching(toks, s[pos + 1])
                # the type is the last word(s) before ")": map the base type word
                k = end - 1
                while k > i and toks[k].kind in (WS, COMMENT):
                    k -= 1
                base = toks[k].upper
                if base in _TYPE_MAP and toks[k].kind == WORD:
                    toks[k].text = _TYPE_MAP[base]
            elif u == "CURRENT_TIMESTAMP":
                t.text = "sqlite_compat.datetime('now')"
            elif u == "CURRENT_DATE":
                t.text = "sqlite_compat.date('now')"
            elif u == "CURRENT_TIME":
                t.text = "sqlite_compat.time('now')"
            elif u in ("DATE", "TIME") and nxt is not None and nxt.text == "(":
                t.text = f"sqlite_compat.{t.text.lower()}"
            elif u in ("SUBSTR", "SUBSTRING") and nxt is not None and nxt.text == "(":
                t.text = "sqlite_compat.substr"
            elif u == "COLLATE" and nxt is not None:
                drop.update({i, s[pos + 1]})
        for i in drop:
            toks[i].text = ""
        self._rewrite_like()

    # ── LIKE: ASCII case-insensitive, no default escape ──

    def _rewrite_like(self) -> None:
        """``x [NOT] LIKE y [ESCAPE z]`` -> ``[NOT] sqlite_compat.like(x, y[, z])``. Postgres's ILIKE folds all of
        Unicode and treats a backslash as an escape by default; SQLite folds ASCII only and has no default escape.
        An operand this cannot delimit keeps ``ILIKE`` (Unicode folding, the one difference left)."""
        toks = self.toks
        s = [i for i in self.sig() if toks[i].text != ""]
        n = len(s)
        for k in range(n):
            t = toks[s[k]]
            if t.upper != "LIKE":
                continue
            neg = k > 0 and toks[s[k - 1]].upper == "NOT"
            left_end = k - 2 if neg else k - 1
            left_start = self._primary_back(s, left_end)
            right_end = self._operand_chain_forward(s, k + 1)
            if left_start is None or right_end is None:
                t.text = "ILIKE"
                continue
            esc_end = None
            if right_end + 1 < n and toks[s[right_end + 1]].upper == "ESCAPE":
                esc_end = self._operand_chain_forward(s, right_end + 2)
                if esc_end is None:
                    t.text = "ILIKE"
                    continue
            first = toks[s[left_start]]
            first.pre = ("NOT " if neg else "") + "sqlite_compat.like(" + first.pre
            if neg:
                toks[s[k - 1]].text = ""
            t.text = ","
            if esc_end is not None:
                toks[s[right_end + 1]].text = ","
                last = toks[s[esc_end]]
            else:
                last = toks[s[right_end]]
            last.post += ")"

    _PRIMARY_STOP = frozenset({"AND", "OR", "NOT", "WHERE", "ON", "WHEN", "THEN", "ELSE", "SELECT", "CASE", "HAVING",
                               "LIKE", "ESCAPE", "IS", "IN", "BETWEEN", "END", "SET", "RETURNING", "FROM", "JOIN"})

    _GROUP_END = frozenset({"HAVING", "ORDER", "LIMIT", "WINDOW", "UNION", "EXCEPT", "INTERSECT", "OFFSET", "FETCH",
                            "FOR", "RETURNING"})

    def _order_groups(self) -> None:
        """SQLite returns a top-level ``GROUP BY`` in group-key order (it sorts to group); postgres may hash. A
        grouped top-level SELECT with no ORDER BY gets ``ORDER BY`` its group keys (NULLs first, as SQLite)."""
        toks = self.toks
        s = [i for i in self.sig() if toks[i].text != "" or toks[i].pre or toks[i].post]
        n = len(s)
        depth = 0
        group_at = None
        last_select = 0
        for k in range(n):
            t = toks[s[k]]
            if t.kind == PUNCT and t.text == "(":
                depth += 1
            elif t.kind == PUNCT and t.text == ")":
                depth -= 1
            elif depth == 0:
                if t.upper == "SELECT":
                    last_select = k
                elif t.upper in ("ORDER", "UNION", "EXCEPT", "INTERSECT"):
                    return
                elif t.upper == "GROUP" and k + 1 < n and toks[s[k + 1]].upper == "BY" and k > last_select:
                    group_at = k
        if group_at is None:
            return False
        keys: list[list[int]] = [[]]
        depth = 0
        end = n
        for k in range(group_at + 2, n):
            t = toks[s[k]]
            if t.kind == PUNCT and t.text == "(":
                depth += 1
            elif t.kind == PUNCT and t.text == ")":
                if depth == 0:
                    end = k
                    break
                depth -= 1
            if depth == 0 and (t.upper in self._GROUP_END or t.text == ";"):
                end = k
                break
            if t.kind == PARAM:
                return  # a bound group key: leave the order alone
            if depth == 0 and t.text == ",":
                keys.append([])
                continue
            keys[-1].append(k)
        if not all(keys):
            return
        having_end = end
        if end < n and toks[s[end]].upper == "HAVING":
            depth = 0
            having_end = n
            for k in range(end + 1, n):
                t = toks[s[k]]
                if t.kind == PUNCT and t.text == "(":
                    depth += 1
                elif t.kind == PUNCT and t.text == ")":
                    if depth == 0:
                        having_end = k
                        break
                    depth -= 1
                if depth == 0 and ((t.upper in self._GROUP_END and t.upper != "HAVING") or t.text == ";"):
                    having_end = k
                    break
        if having_end == 0:
            return
        render = lambda idxs: "".join(toks[i].pre + toks[i].text + toks[i].post
                                      for i in range(s[idxs[0]], s[idxs[-1]] + 1))
        order = ", ".join(render(key) + " NULLS FIRST" for key in keys)
        toks[s[having_end - 1]].post += f" ORDER BY {order}"
        return True

    _AGGREGATES = frozenset({"COUNT", "SUM", "MAX", "MIN", "AVG", "TOTAL", "GROUP_CONCAT", "STRING_AGG",
                             "JSON_GROUP_ARRAY", "JSON_GROUP_OBJECT", "JSONB_AGG", "BOOL_OR", "BOOL_AND"})
    _SCAN_STOP = frozenset({"JOIN", "UNION", "EXCEPT", "INTERSECT", "GROUP", "ORDER", "DISTINCT", "WINDOW",
                            "OVER", "WITH", "RETURNING", "FOR"})

    def _scan_order(self) -> None:
        """SQLite returns an unordered single-table read in the order it walked: the primary key for a range on
        a (non-rowid) primary key, else rowid order (a full scan, and an equality probe of an index, both yield
        rowid order). Postgres promises none, so such a read gets that order spelled out."""
        toks = self.toks
        s = [i for i in self.sig() if toks[i].text != "" or toks[i].pre or toks[i].post]
        n = len(s)
        if not n or toks[s[0]].upper != "SELECT":
            return
        depth = 0
        from_at = where_at = None
        tail_at = n  # LIMIT / OFFSET / ';'
        for k in range(n):
            t = toks[s[k]]
            if from_at is None and t.upper in self._AGGREGATES and k + 1 < n and toks[s[k + 1]].text == "(":
                return  # an aggregate anywhere in the result columns (COALESCE(MAX(id), 0) too)
            if t.kind == PUNCT and t.text == "(":
                depth += 1
                continue
            if t.kind == PUNCT and t.text == ")":
                depth -= 1
                continue
            if depth:
                continue
            u = t.upper
            if u in self._SCAN_STOP:
                return
            if u == "FROM" and from_at is None:
                from_at = k
            elif u == "WHERE" and from_at is not None and where_at is None:
                where_at = k
            elif u in ("LIMIT", "OFFSET", "HAVING") or t.text == ";":
                if u == "HAVING":
                    return
                tail_at = k
                break
            elif from_at is not None and where_at is None and k > from_at + 1 and t.text == ",":
                return  # a comma join
        if from_at is None or from_at + 1 >= n:
            return
        tab = toks[s[from_at + 1]]
        if tab.kind not in (WORD, QIDENT) or (from_at + 2 < n and toks[s[from_at + 2]].text in (".", "(")):
            return
        table = _unquote(tab.text).lower()
        alias = None
        k = from_at + 2
        if k < n and toks[s[k]].upper == "AS":
            k += 1
        if k < n and toks[s[k]].kind in (WORD, QIDENT) and toks[s[k]].upper not in ("WHERE", "LIMIT", "OFFSET",
                                                                                  "INDEXED", "NOT"):
            alias = _ident(toks[s[k]].text)
        prefix = f"{alias}." if alias else ""
        order = None
        pk = self.catalog.pk(table)
        intpk = self.catalog.rowid_alias(table)
        if len(pk) == 1 and not intpk and where_at is not None:
            col = pk[0].lower()
            for j in range(where_at + 1, tail_at):
                tj = toks[s[j]]
                name = _unquote(tj.text).lower() if tj.kind in (WORD, QIDENT) else None
                if name != col:
                    continue
                nxt = toks[s[j + 1]] if j + 1 < tail_at else None
                if nxt is not None and (nxt.text in (">", ">=", "<", "<=") or nxt.upper == "BETWEEN"):
                    order = prefix + _ident(pk[0])
                    break
        if order is None and intpk:
            order = prefix + _ident(intpk)
        if order is None:
            return
        toks[s[tail_at - 1]].post += f" ORDER BY {order}"

    def _primary_back(self, s: list[int], end: int) -> Optional[int]:
        """The sig index where the primary expression ending at ``end`` starts; None when it is not one."""
        toks = self.toks
        if end < 0:
            return None
        t = toks[s[end]]
        if t.kind == PUNCT and t.text == ")":
            depth = 0
            j = end
            while j >= 0:
                tj = toks[s[j]]
                if tj.kind == PUNCT and tj.text == ")":
                    depth += 1
                elif tj.kind == PUNCT and tj.text == "(":
                    depth -= 1
                    if depth == 0:
                        break
                j -= 1
            if j < 0:
                return None
            if j > 0 and toks[s[j - 1]].kind == WORD and toks[s[j - 1]].upper not in self._PRIMARY_STOP:
                j -= 1
                if j > 1 and toks[s[j - 1]].text == "." and toks[s[j - 2]].kind in (WORD, QIDENT):
                    j -= 2
            start = j
        elif t.kind in (STR, PARAM, NUM, QIDENT) or (t.kind == WORD and t.upper not in self._PRIMARY_STOP):
            start = end
            if end > 1 and toks[s[end - 1]].text == "." and toks[s[end - 2]].kind in (WORD, QIDENT):
                start = end - 2
        else:
            return None
        if start > 0 and toks[s[start - 1]].text in ("||", "+", "-", "*", "/", "%", "."):
            return None  # an operator chain on the left: leave it to ILIKE
        return start

    def _operand_chain_forward(self, s: list[int], start: int) -> Optional[int]:
        """The sig index of the last token of ``primary (|| primary)*`` starting at ``start``; None if not one."""
        toks = self.toks
        n = len(s)
        k = start
        while True:
            if k >= n:
                return None
            t = toks[s[k]]
            if t.kind == PUNCT and t.text == "(":
                close = _find_matching(toks, s[k])
                k = next(j for j in range(k, n) if s[j] == close)
            elif t.kind in (STR, PARAM, NUM, QIDENT) or (t.kind == WORD and t.upper not in self._PRIMARY_STOP):
                if k + 2 < n and toks[s[k + 1]].text == "." and toks[s[k + 2]].kind in (WORD, QIDENT):
                    k += 2
                if k + 1 < n and toks[s[k + 1]].kind == PUNCT and toks[s[k + 1]].text == "(" and t.kind == WORD:
                    close = _find_matching(toks, s[k + 1])
                    k = next(j for j in range(k + 1, n) if s[j] == close)
            else:
                return None
            if k + 1 < n and toks[s[k + 1]].text == "||":
                k += 2
                continue
            return k

    def _squash_ws_after(self, i: int) -> None:
        k = i + 1
        while k < len(self.toks) and self.toks[k].kind == WS:
            self.toks[k].text = "" if k > i + 1 else " "
            k += 1

    def _has_top_level_comma(self, open_idx: int, close_idx: int) -> bool:
        depth = 0
        for k in range(open_idx, close_idx + 1):
            t = self.toks[k]
            if t.text == "(":
                depth += 1
            elif t.text == ")":
                depth -= 1
            elif t.text == "," and depth == 1:
                return True
        return False

    def _finish_params(self, toks: Optional[list[Tok]] = None) -> str:
        toks = self.toks if toks is None else toks
        out = []
        next_pos = 0
        for t in toks:
            if t.kind == PARAM and t.text == "":
                next_pos += 1  # a parameter whose clause was dropped: its value is skipped
                continue
            if t.kind == PARAM:
                p = t.text
                if p == "?":
                    self.positional = True
                    if t.typed:
                        self.typed_params.append(len(self.param_order))
                    self.param_order.append(next_pos); next_pos += 1
                    out.append(t.pre + "%s" + t.cast + t.post)
                elif p[0] == "?":
                    self.numbered = True
                    if t.typed:
                        self.typed_params.append(len(self.param_order))
                    self.param_order.append(int(p[1:]) - 1)
                    out.append(t.pre + "%s" + t.cast + t.post)
                else:
                    self.named = True
                    if t.typed:
                        self.typed_names.append(p[1:])
                    out.append(t.pre + f"%({p[1:]})s" + t.cast + t.post)
                continue
            out.append((t.pre + t.text + t.post).replace("%", "%%") if (t.pre or t.post) else t.text.replace("%", "%%"))
        if self.named and (self.positional or self.numbered):
            raise TranslationError("mixed named and positional parameters")
        if self.numbered and self.positional:
            # "?" after "?NNN" takes the next number: rebuild sequentially
            pass
        return "".join(out)

    # -- PRAGMA --------------------------------------------------------------------------------
    def _pragma(self) -> Translation:
        m = re.match(r"\s*PRAGMA\s+(?:(\w+)\.)?(\w+)\s*(?:=\s*(.+?)|\(\s*(.+?)\s*\))?\s*;?\s*$", self.sql, re.I | re.S)
        if not m:
            raise TranslationError(f"unparsed PRAGMA: {self.sql!r}")
        _schema, name, assigned, arg = m.groups()
        clean = lambda v: _unquote(v.strip().strip("'\"")) if v else None  # noqa: E731
        return Translation("pragma", pragma=(name.lower(), clean(arg), clean(assigned)))

    # -- DDL -----------------------------------------------------------------------------------
    def _ddl_expr(self, what: str) -> Translation:
        self._structural()
        self._coerce_boolean_operands()
        self._rewrite_calls()
        self._boolean_literals()
        self._rewrite_common(ddl=True)
        text = self._finish_params()
        if what == "DROP":
            text = re.sub(r"\bDROP\s+(TABLE|VIEW)\s+(IF\s+EXISTS\s+)?([\w\".]+)\s*;?\s*$",
                          lambda mm: f"DROP {mm.group(1)} {mm.group(2) or ''}{mm.group(3)} CASCADE", text, flags=re.I)
        return Translation("sql", text=text, is_ddl=True)

    def _alter(self) -> Translation:
        # ALTER TABLE t ADD [COLUMN] c type ... | RENAME [COLUMN] a TO b | RENAME TO t2 | DROP COLUMN c
        s = self.sig()
        words = [self.toks[i].upper for i in s]
        if "ADD" in words:
            k = words.index("ADD")
            start = s[k + 1] if words[k + 1] != "COLUMN" else s[k + 2]
            coldef_toks = self.toks[start:]
            coldef, info = self._column_def(coldef_toks, table=None)
            head = self.emit(self.toks[:s[k]]).strip()
            tm = re.match(r"^ALTER\s+TABLE\s+(\S+)", head, re.I)
            if tm:
                tname = _unquote(tm.group(1).split(".")[-1]).lower()
                if tname in self.catalog.columns and info["name"] not in self.catalog.columns[tname]:
                    self.catalog.columns[tname] = self.catalog.columns[tname] + (info["name"],)
                if info.get("text"):
                    self.catalog.text_columns[tname] = self.catalog.text_columns.get(tname, frozenset()) | {info["name"].lower()}
            head = re.sub(r"^ALTER\s+TABLE\s+(\S+)", lambda mm: f"ALTER TABLE {_ident(mm.group(1))}", head, flags=re.I)
            return Translation("sql", text=self._finish_params([Tok(WORD, f"{head} ADD COLUMN IF NOT EXISTS {coldef}")]), is_ddl=True)
        self._rewrite_common(ddl=True)
        return Translation("sql", text=self._finish_params(), is_ddl=True)

    def _create_table(self) -> Translation:
        sql = self.sql.strip().rstrip(";")
        m = re.match(r"\s*CREATE\s+(TEMP\s+|TEMPORARY\s+)?TABLE\s+(IF\s+NOT\s+EXISTS\s+)?((?:[\w\"`\[\]]+\.)?[\w\"`\[\]]+)\s*", sql, re.I)
        if not m:
            raise TranslationError(f"unparsed CREATE TABLE: {sql[:80]!r}")
        table = _unquote(m.group(3).split(".")[-1])
        rest = sql[m.end():]
        if re.match(r"AS\s+SELECT", rest, re.I):
            sub = _Translator(rest[2:].strip(), self.catalog)
            sub._rewrite_common()
            return Translation("sql", text=f"CREATE TABLE {m.group(2) or ''}{_ident(table)} AS " + sub._finish_params(), is_ddl=True)
        toks = tokenize(rest)
        si = _sig(toks)
        if not si or toks[si[0]].text != "(":
            raise TranslationError(f"unparsed CREATE TABLE body for {table!r}")
        end = _find_matching(toks, si[0])
        options = "".join(t.text for t in toks[end + 1:]).upper()
        without_rowid = "WITHOUT" in options and "ROWID" in options
        # split the body on top-level commas
        parts, depth, cur = [], 0, []
        for t in toks[si[0] + 1:end]:
            if t.text == "(":
                depth += 1
            elif t.text == ")":
                depth -= 1
            if t.text == "," and depth == 0:
                parts.append(cur); cur = []
                continue
            cur.append(t)
        if cur:
            parts.append(cur)
        out_parts: list[str] = []
        col_names: list[str] = []
        integer_pk: Optional[str] = None
        pk_cols: tuple[str, ...] = ()
        text_cols: set[str] = set()
        constraint_words = ("CONSTRAINT", "PRIMARY", "UNIQUE", "CHECK", "FOREIGN")
        for part in parts:
            ps = _sig(part)
            if not ps:
                continue
            first = part[ps[0]].upper
            if first in constraint_words:
                txt = self._table_constraint(part)
                if txt:
                    out_parts.append(txt)
                mm = re.search(r"PRIMARY\s+KEY\s*\(([^)]*)\)", "".join(t.text for t in part), re.I)
                if mm:
                    pk_cols = tuple(_unquote(c.strip().split()[0]) for c in mm.group(1).split(",") if c.strip())
                continue
            coldef, info = self._column_def(part, table=table)
            if info.get("integer_pk"):
                integer_pk = info["name"]
                pk_cols = (info["name"],)
            elif info.get("pk"):
                pk_cols = (info["name"],)
            col_names.append(info["name"])
            if info.get("text"):
                text_cols.add(info["name"].lower())
            out_parts.append(coldef)
        if pk_cols:
            self.catalog.primary_keys[table.lower()] = pk_cols
        if integer_pk and not without_rowid:
            self.catalog.integer_pk[table.lower()] = integer_pk
        self.catalog.columns[table.lower()] = tuple(col_names)
        self.catalog.text_columns[table.lower()] = frozenset(text_cols)
        ifne = "IF NOT EXISTS " if m.group(2) else ""
        stmts = [Translation("sql", text=f"CREATE TABLE {ifne}{_ident(table)} (\n    " + ",\n    ".join(out_parts) + "\n)", is_ddl=True)]
        if integer_pk and not without_rowid:
            stmts.append(Translation("sql", text=_rowid_alias_trigger_sql(table, integer_pk), is_ddl=True))
        return Translation("script", statements=tuple(stmts), is_ddl=True) if len(stmts) > 1 else stmts[0]

    def _table_constraint(self, part: list[Tok]) -> str:
        sub = _Translator("", self.catalog)
        sub.toks = [Tok(t.kind, t.text) for t in part]
        text = "".join(t.text for t in sub.toks)
        # SQLite-only conflict clauses on constraints
        text = re.sub(r"\bON\s+CONFLICT\s+(REPLACE|IGNORE|ABORT|FAIL|ROLLBACK)\b", "", text, flags=re.I)
        sub.toks = tokenize(text)
        sub._quote_words = set(_PG_RESERVED - _SQLITE_RESERVED)  # a column the table names, e.g. PRIMARY KEY (grant)
        sub._rewrite_calls()
        sub._rewrite_common(ddl=True)
        return sub._finish_params().strip()

    def _column_def(self, part: list[Tok], *, table: Optional[str]) -> tuple[str, dict]:
        ps = _sig(part)
        name_tok = part[ps[0]]
        name = _unquote(name_tok.text)
        k = 1
        type_words: list[str] = []
        while k < len(ps) and part[ps[k]].kind == WORD and part[ps[k]].upper not in (
                "PRIMARY", "NOT", "NULL", "DEFAULT", "UNIQUE", "CHECK", "REFERENCES", "COLLATE", "CONSTRAINT",
                "GENERATED", "AS", "ON"):
            type_words.append(part[ps[k]].upper); k += 1
        # a type may carry "(n)" / "(n,m)"
        if k < len(ps) and part[ps[k]].text == "(" and type_words:
            k_end = _find_matching(part, ps[k])
            k = next((n for n, i in enumerate(ps) if i > k_end), len(ps))
        base = type_words[0] if type_words else ""
        pg_type = _TYPE_MAP.get(base, "text" if not base else ("bigint" if "INT" in base else
                                 "double precision" if any(x in base for x in ("REAL", "FLOA", "DOUB")) else
                                 "bytea" if "BLOB" in base else "text"))
        rest_toks = part[ps[k]:] if k < len(ps) else []
        rest = "".join(t.text for t in rest_toks)
        rest_u = rest.upper()
        info = {"name": name, "pk": "PRIMARY KEY" in re.sub(r"\s+", " ", rest_u),
                "text": any(w in " ".join(type_words) for w in ("CHAR", "CLOB", "TEXT"))}
        rest = re.sub(r"\bAUTOINCREMENT\b", "", rest, flags=re.I)
        rest = re.sub(r"\bON\s+CONFLICT\s+(REPLACE|IGNORE|ABORT|FAIL|ROLLBACK)\b", "", rest, flags=re.I)
        rest = re.sub(r"\bPRIMARY\s+KEY\s+(ASC|DESC)\b", "PRIMARY KEY", rest, flags=re.I)
        if info["pk"] and base in ("INTEGER",) and len(type_words) == 1:
            info["integer_pk"] = True
        sub = _Translator("", self.catalog)
        sub.toks = tokenize(rest)
        sub._rewrite_calls()
        sub._rewrite_common(ddl=True)
        rest_pg = sub._finish_params().strip()
        # GENERATED ALWAYS AS (expr) [VIRTUAL|STORED] → postgres supports STORED only
        rest_pg = re.sub(r"\bVIRTUAL\b", "STORED", rest_pg, flags=re.I)
        if re.search(r"\bGENERATED\s+ALWAYS\s+AS\b|\bAS\s*\(", rest_pg, re.I) and not re.search(r"\bSTORED\b", rest_pg, re.I):
            rest_pg += " STORED"
        if re.match(r"AS\s*\(", rest_pg, re.I):
            rest_pg = "GENERATED ALWAYS " + rest_pg
        if pg_type == "text" and "COLLATE" not in rest_pg.upper():
            pg_type = 'text COLLATE "C"'
        return f"{_ident(name)} {pg_type}{(' ' + rest_pg) if rest_pg else ''}", info

    def _drop_trigger(self) -> Translation:
        m = re.match(r"\s*DROP\s+TRIGGER\s+(IF\s+EXISTS\s+)?((?:[\w\"`\[\]]+\.)?[\w\"`\[\]]+)\s*;?\s*$", self.sql, re.I)
        if not m:
            raise TranslationError(f"unparsed DROP TRIGGER: {self.sql!r}")
        return Translation("drop_trigger", pragma=(_unquote(m.group(2).split(".")[-1]), bool(m.group(1))), is_ddl=True)

    def _create_trigger(self) -> Translation:
        sql = self.sql.strip().rstrip(";")
        m = re.match(
            r"\s*CREATE\s+(?:TEMP\s+|TEMPORARY\s+)?TRIGGER\s+(IF\s+NOT\s+EXISTS\s+)?((?:[\w\"`\[\]]+\.)?[\w\"`\[\]]+)\s+"
            r"(BEFORE\s+|AFTER\s+|INSTEAD\s+OF\s+)?(INSERT|DELETE|UPDATE(?:\s+OF\s+.+?)?)\s+ON\s+([\w\"`\[\]]+)\s+"
            r"(FOR\s+EACH\s+ROW\s+)?(?:WHEN\s+(.+?)\s+)?BEGIN\s+(.*)\s+END\s*$", sql, re.I | re.S)
        if not m:
            raise TranslationError(f"unparsed CREATE TRIGGER: {sql[:120]!r}")
        ifne, name, timing, event, table, _each, when, body = m.groups()
        name = _unquote(name.split(".")[-1])
        table = _unquote(table)
        timing = (timing or "BEFORE ").strip().upper()
        if timing.startswith("INSTEAD"):
            raise TranslationError("INSTEAD OF triggers are not supported")
        event = re.sub(r"\s+", " ", event.strip())
        ev_m = re.match(r"UPDATE\s+OF\s+(.+)", event, re.I)
        if ev_m:
            cols = ", ".join(_ident(c.strip()) for c in ev_m.group(1).split(","))
            event = f"UPDATE OF {cols}"
        body_stmts = []
        for stmt in split_statements(body):
            stmt_tr = _Translator(stmt, self.catalog)
            stmt_tr._rewrite_insert_or()
            stmt_tr._structural()
            stmt_tr._coerce_boolean_operands()
            stmt_tr._rewrite_calls()
            stmt_tr._boolean_literals()
            if stmt_tr.words(1) == ["INSERT"]:
                stmt_tr._qualify_upsert_columns()
            stmt_tr._rewrite_common()
            text = stmt_tr._finish_params().replace("%%", "%")
            # RAISE(ABORT|FAIL|ROLLBACK, 'msg') / RAISE(IGNORE)
            text = _raise_to_plpgsql(text)
            if re.match(r"\s*SELECT\b", text, re.I) and "RAISE EXCEPTION" not in text:
                text = re.sub(r"^\s*SELECT\b", "PERFORM", text, flags=re.I)
            body_stmts.append(text.strip().rstrip(";") + ";")
        when_pg = None
        if when:
            wt = _Translator("WHERE " + when, self.catalog)
            wt._coerce_boolean_operands()
            wt.toks = wt.toks[1:]  # drop the WHERE that framed the condition
            wt._rewrite_calls()
            wt._rewrite_common()
            when_pg = wt._finish_params().replace("%%", "%")
        fn = _trigger_function_name(name)
        returns = "RETURN NULL;" if timing == "AFTER" else ("RETURN OLD;" if event.upper() == "DELETE" else "RETURN NEW;")
        inner = "\n    ".join(body_stmts)
        if when_pg:
            inner = f"IF {when_pg} THEN\n    {inner}\n    END IF;"
        fn_sql = (f"CREATE OR REPLACE FUNCTION {fn}() RETURNS trigger LANGUAGE plpgsql AS $kacrm$\nBEGIN\n    {inner}\n    {returns}\nEND\n$kacrm$")
        trg_sql = (f"CREATE TRIGGER {_ident(name)} {timing} {event} ON {_ident(table)} "
                   f"FOR EACH ROW EXECUTE FUNCTION {fn}()")
        if ifne:
            trg_sql = (f"DO $kacrm$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                       f"WHERE t.tgname = {_sql_str(name)} AND c.relnamespace = current_schema()::regnamespace) THEN "
                       f"EXECUTE {_sql_str(trg_sql)}; END IF; END $kacrm$")
        return Translation("script", statements=(Translation("sql", text=fn_sql, is_ddl=True),
                                                 Translation("sql", text=trg_sql, is_ddl=True)), is_ddl=True)


_SQL_KEYWORDS = frozenset({"NULL", "TRUE", "FALSE", "EXISTS", "NOT", "SELECT", "CASE", "IN", "LIKE", "GLOB", "IS",
                           "BETWEEN", "DISTINCT", "ALL", "ANY", "CAST", "CURRENT_TIMESTAMP", "CONFLICT", "RAISE"})
_CLAUSE_WORDS = frozenset({"WHERE", "SET", "ON", "USING", "JOIN", "LEFT", "RIGHT", "INNER", "OUTER", "CROSS", "FULL",
                           "NATURAL", "GROUP", "ORDER", "LIMIT", "HAVING", "WINDOW", "UNION", "EXCEPT", "INTERSECT",
                           "VALUES", "SELECT", "DEFAULT", "RETURNING", "INDEXED", "NOT", "OFFSET", "AS", "WITH"})

# JSON functions whose value arguments SQLite stores by their SQL type (and JSON-typed values as JSON).
_JSON_RESULT_FUNCS = frozenset({"JSON", "JSON_OBJECT", "JSON_ARRAY", "JSON_SET", "JSON_INSERT", "JSON_REPLACE",
                                "JSON_PATCH", "JSON_REMOVE", "JSON_QUOTE", "JSON_GROUP_ARRAY", "JSON_GROUP_OBJECT",
                                "JSON_MUTATE", "JSON_OBJECT_V", "JSON_ARRAY_V"})
_REWRITTEN_CALLS = frozenset({"JSON_SET", "JSON_INSERT", "JSON_REPLACE", "JSON_OBJECT", "JSON_ARRAY",
                              "JSON_GROUP_ARRAY", "JSON_GROUP_OBJECT", "IIF", "CHAR"})


def _blob_literal(hexdigits: str) -> str:
    """An ``X'..'`` literal: text when its bytes are UTF-8 (SQLite's string functions read a blob as text), else bytea."""
    try:
        text = bytes.fromhex(hexdigits).decode("utf-8")
    except ValueError:
        return "'\\x" + hexdigits + "'::bytea"
    if all(c.isprintable() or c in "\t\n\r" for c in text):
        body = text.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
        return "E'" + body + "'"
    return "convert_from('\\x" + hexdigits + "'::bytea, 'UTF8')"


def _call(name: str, args: Iterable[list[Tok]]) -> list[Tok]:
    """Tokens of ``name(arg, arg, ...)`` with balanced PUNCT parentheses."""
    out = [Tok(WORD, name), Tok(PUNCT, "(")]
    for n, arg in enumerate(args):
        if n:
            out += [Tok(PUNCT, ","), Tok(WS, " ")]
        out += arg
    out.append(Tok(PUNCT, ")"))
    return out


def _sql_str(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _trigger_function_name(trigger: str) -> str:
    base = re.sub(r"[^a-z0-9_]", "_", trigger.lower())[:40]
    return f"trgfn_{base}_{hashlib.sha1(trigger.encode()).hexdigest()[:8]}"


def _rowid_alias_trigger_sql(table: str, column: str) -> str:
    """SQLite fills a NULL ``INTEGER PRIMARY KEY`` with max+1; an explicit value advances it.
    A per-table sequence and a BEFORE INSERT trigger give postgres the same behaviour."""
    seq = f"{re.sub(r'[^a-z0-9_]', '_', table.lower())[:40]}_{re.sub(r'[^a-z0-9_]', '_', column.lower())[:15]}_seq"
    col = _ident(column)
    fn = _trigger_function_name(f"{table}_{column}_rowid_alias")
    return (
        f"DO $kacrm$ BEGIN\n"
        f"  CREATE SEQUENCE IF NOT EXISTS {seq};\n"
        f"  EXECUTE 'CREATE OR REPLACE FUNCTION {fn}() RETURNS trigger LANGUAGE plpgsql AS $f$ BEGIN "
        f"IF NEW.{col} IS NULL THEN NEW.{col} := nextval(''{seq}''); "
        f"ELSIF NEW.{col} > (SELECT CASE WHEN is_called THEN last_value ELSE last_value - 1 END FROM {seq}) "
        f"THEN PERFORM setval(''{seq}'', NEW.{col}); END IF; RETURN NEW; END $f$';\n"
        f"  IF NOT EXISTS (SELECT 1 FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid WHERE t.tgname = '{fn}' "
        f"AND c.relname = {_sql_str(table.lower())} AND c.relnamespace = current_schema()::regnamespace) THEN\n"
        f"    EXECUTE 'CREATE TRIGGER {fn} BEFORE INSERT ON {_ident(table)} FOR EACH ROW EXECUTE FUNCTION {fn}()';\n"
        f"  END IF;\n"
        f"END $kacrm$"
    )


_RAISE_RE = re.compile(r"\bSELECT\s+RAISE\s*\(\s*(ABORT|FAIL|ROLLBACK|IGNORE)\s*(?:,\s*('(?:[^']|'')*'))?\s*\)", re.I)
_RAISE_BARE_RE = re.compile(r"\bRAISE\s*\(\s*(ABORT|FAIL|ROLLBACK|IGNORE)\s*(?:,\s*('(?:[^']|'')*'))?\s*\)", re.I)


def _raise_to_plpgsql(text: str) -> str:
    """``SELECT RAISE(ABORT, 'm') [WHERE cond]`` → ``IF cond THEN RAISE EXCEPTION 'm'; END IF``."""
    m = re.match(r"\s*SELECT\s+RAISE\s*\(\s*(ABORT|FAIL|ROLLBACK|IGNORE)\s*(?:,\s*('(?:[^']|'')*'))?\s*\)\s*(?:WHERE\s+(.+))?$",
                 text.strip().rstrip(";"), re.I | re.S)
    if m:
        kind, msg, cond = m.groups()
        action = "RETURN NULL" if kind.upper() == "IGNORE" else f"RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = {msg or _sql_str('constraint failed')}"
        return f"IF {cond} THEN {action}; END IF" if cond else action
    if _RAISE_BARE_RE.search(text):
        # RAISE inside an expression (CASE ... THEN RAISE(...)): call the compat function
        return _RAISE_BARE_RE.sub(lambda mm: f"sqlite_compat.raise_abort({mm.group(2) or _sql_str('constraint failed')})", text)
    return text
