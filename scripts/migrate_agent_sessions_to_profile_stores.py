#!/usr/bin/env python3
"""Move the legacy ``agent_sessions`` / ``agent_messages`` tables into the Hermes v1.0 profile stores.

Before Hermes v1.0, KaCRM kept every agent conversation in two shared tables of the CRM database
(``agent_sessions`` / ``agent_messages``, alembic 0031+). Hermes v1.0 keeps them per profile; with
``persistence.provider: postgres`` each profile's store is a schema of the same database
(``hermes_cloud.app.persistence_pg``). This script copies every legacy session into the default profile of
the user it belongs to, through upstream's own ``maintenance.import_sessions`` (the same validation, counters,
display order and message identity as ``hermes sessions import``).

* Read-only on the legacy tables: they stay as the backup. Drop them in a later release once verified.
* Idempotent: a session id the profile store already holds is skipped, so the script can be re-run.
* The SPA's per-turn timing (``turn_meta``) moves to the store's ``kacrm_turn_meta``; per-message step timing
  (``duration_ms``) has no place in Hermes v1.0's transcript and is not carried over.
* No Interaction Log duplicates: the legacy writer already emitted ``agent.message`` rows for these messages,
  so the import connection sets ``kacrm.skip_outbox`` and the outbox rows of imported sessions are cleared.
* A session whose ``user_id`` is not a numeric CRM user, or whose user has no active default profile, is
  reported and left where it is.

Usage (the CRM DSN as the app uses it; ``--dry-run`` reports without writing)::

    HERMES_HOME_ROOT=~/.hermes CRM_DATABASE_URL=postgresql:///kacrm \\
        python scripts/migrate_agent_sessions_to_profile_stores.py [--dry-run] [--user-id 7]

It needs the upgraded Hermes (v1.0+) importable: the repository's ``hermes/`` checkout with KaCRM's patches
applied, or ``--hermes-dir``.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

REPO_ROOT = Path(__file__).resolve().parents[1]
logger = logging.getLogger("kacrm.migrate_agent_sessions")

# The legacy writer's content markers (hermes_cloud/app/agent_session_pg.py): structured content was stored as
# JSON text behind one of these prefixes.
_LEGACY_JSON_PREFIXES = ("​hermes-json:", "\x00json:")
# upstream's import limits (persistence.housekeeping.maintenance), with headroom for the payload's framing.
_MAX_SESSIONS = 500
_MAX_MESSAGES_PER_SESSION = 10_000
_MAX_TOTAL_MESSAGES = 50_000
_MAX_SESSION_BYTES = 5 * 1024 * 1024
_MAX_TOTAL_BYTES = 24 * 1024 * 1024

_SESSION_COLUMNS = (
    "id", "source", "user_id", "model", "model_config", "system_prompt", "parent_session_id", "started_at",
    "ended_at", "end_reason", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
    "reasoning_tokens", "billing_provider", "billing_base_url", "billing_mode", "estimated_cost_usd",
    "actual_cost_usd", "cost_status", "cost_source", "pricing_version", "title", "api_call_count", "chat_name",
    "cwd", "git_branch", "git_repo_root",
)
_MESSAGE_COLUMNS = (
    "id", "session_id", "role", "content", "tool_call_id", "tool_calls", "tool_name", "timestamp", "token_count",
    "finish_reason", "reasoning", "reasoning_content", "reasoning_details", "codex_reasoning_items",
    "codex_message_items", "platform_message_id", "observed", "api_content", "display_kind", "display_metadata",
    "message_uid", "absorbed_message_uids", "tool_call_uids", "tool_call_uid", "effect_disposition",
)


@dataclass
class Report:
    users: int = 0
    imported: int = 0
    skipped_existing: int = 0
    detached: int = 0
    unmapped: dict[str, int] = field(default_factory=dict)
    oversize: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"users": self.users, "imported": self.imported, "skipped_existing": self.skipped_existing,
                "detached": self.detached, "unmapped_sessions_by_user_id": self.unmapped,
                "oversize_sessions": self.oversize, "errors": self.errors}


def _decode_legacy_content(content: Any) -> Any:
    if isinstance(content, str):
        for prefix in _LEGACY_JSON_PREFIXES:
            if content.startswith(prefix):
                try:
                    return json.loads(content[len(prefix):])
                except ValueError:
                    return content
    return content


def _existing_columns(conn, table: str) -> set[str]:
    rows = conn.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() "
        "AND table_name = %s", (table,)).fetchall()
    return {r[0] for r in rows}


def _select_list(wanted: Iterable[str], present: set[str]) -> str:
    return ", ".join(c if c in present else f"NULL AS {c}" for c in wanted)


def _legacy_user_ids(conn, only: Optional[str]) -> list[Optional[str]]:
    if only is not None:
        return [only]
    return [r[0] for r in conn.execute("SELECT DISTINCT user_id FROM agent_sessions ORDER BY user_id").fetchall()]


def _default_profile_id(conn, uid: int) -> Optional[str]:
    row = conn.execute(
        "SELECT p.id FROM profiles p JOIN users u ON u.username = p.id "
        "WHERE u.id = %s AND p.is_default = TRUE AND p.is_active = TRUE LIMIT 1", (uid,)).fetchone()
    return None if row is None else str(row[0])


def _session_payloads(conn, user_id: str, session_cols: set[str], message_cols: set[str]) -> Iterator[dict]:
    """The user's legacy sessions as import payloads, parents before children (by ``started_at``)."""
    sessions = conn.execute(
        f"SELECT {_select_list(_SESSION_COLUMNS, session_cols)} FROM agent_sessions "
        f"WHERE user_id = %s ORDER BY started_at, id", (user_id,)).fetchall()
    names = list(_SESSION_COLUMNS)
    for row in sessions:
        session = dict(zip(names, row))
        chat_name = session.pop("chat_name", None)
        session["title"] = (chat_name or session.get("title") or None)
        if session.get("model_config") is not None and not isinstance(session["model_config"], dict):
            session["model_config"] = None
        messages = []
        for mrow in conn.execute(
                f"SELECT {_select_list(_MESSAGE_COLUMNS, message_cols)} FROM agent_messages "
                f"WHERE session_id = %s ORDER BY timestamp, id", (session["id"],)):
            msg = dict(zip(_MESSAGE_COLUMNS, mrow))
            msg.pop("id")
            msg.pop("session_id")
            msg["content"] = _decode_legacy_content(msg["content"])
            msg["observed"] = 1 if msg.get("observed") else 0
            messages.append({k: v for k, v in msg.items() if v is not None})
        session["messages"] = messages
        yield {k: v for k, v in session.items() if v is not None or k == "messages"}


def _size(payload: dict) -> int:
    return len(json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"))


def _chunks(payloads: Iterable[dict], report: Report) -> Iterator[list[dict]]:
    chunk: list[dict] = []
    messages = size = 0
    for payload in payloads:
        n, b = len(payload["messages"]), _size(payload)
        if n > _MAX_MESSAGES_PER_SESSION or b > _MAX_SESSION_BYTES:
            report.oversize.append(str(payload["id"]))
            continue
        if chunk and (len(chunk) >= _MAX_SESSIONS or messages + n > _MAX_TOTAL_MESSAGES
                      or size + b > _MAX_TOTAL_BYTES):
            yield chunk
            chunk, messages, size = [], 0, 0
        chunk.append(payload)
        messages += n
        size += b
    if chunk:
        yield chunk


def _unique_titles(chunk: list[dict], taken: set[str]) -> None:
    """Titles are unique within a profile: a repeated one keeps its text and gains the session id's tail."""
    for payload in chunk:
        title = payload.get("title")
        if not title:
            continue
        candidate = title
        if candidate in taken:
            candidate = f"{title} ({str(payload['id'])[-8:]})"
        payload["title"] = candidate
        taken.add(candidate)


class _ProfileStore:
    """One profile's postgres store, opened the way its gateway opens it."""

    def __init__(self, profile_dir: Path, dsn: str) -> None:
        from hermes_cloud.app.persistence_pg.backend import PgBackend
        from persistence_assembly import profile_scope

        self.scope = profile_scope(home=profile_dir)
        self.backend = PgBackend({self.scope.hermes_home_key: self.scope.profile_dir / "state.db"}, dsn=dsn)
        self.store = self.backend.open(self.scope)
        holder = self.store.holder()
        self.schema = holder.schema
        # Rows the legacy writer already put in the Interaction Log must not be queued again.
        with holder._lock:
            holder._writer().raw.execute("SET kacrm.skip_outbox = '1'")

    def titles(self) -> set[str]:
        with self.store.holder()._read_ctx() as conn:
            return {r[0] for r in conn.execute("SELECT title FROM sessions WHERE title IS NOT NULL").fetchall()}

    def existing(self, ids: list[str]) -> set[str]:
        with self.store.holder()._read_ctx() as conn:
            marks = ",".join("?" for _ in ids)
            return {r[0] for r in conn.execute(f"SELECT id FROM sessions WHERE id IN ({marks})", ids).fetchall()}

    def close(self) -> None:
        self.backend.close()


def migrate(dsn: str, hermes_home: Path, *, only_user: Optional[str] = None, dry_run: bool = False) -> Report:
    import psycopg

    report = Report()
    with psycopg.connect(dsn, autocommit=True) as conn:
        if conn.execute("SELECT to_regclass('agent_sessions') IS NULL").fetchone()[0]:
            logger.info("no legacy agent_sessions table: nothing to migrate")
            return report
        session_cols = _existing_columns(conn, "agent_sessions")
        message_cols = _existing_columns(conn, "agent_messages")
        for raw_user in _legacy_user_ids(conn, only_user):
            key = "" if raw_user is None else str(raw_user)
            uid = int(key) if key.isdigit() else None
            profile_id = _default_profile_id(conn, uid) if uid is not None else None
            if profile_id is None:
                count = conn.execute("SELECT count(*) FROM agent_sessions WHERE user_id IS NOT DISTINCT FROM %s",
                                     (raw_user,)).fetchone()[0]
                report.unmapped[key or "<null>"] = int(count)
                continue
            report.users += 1
            payloads = list(_session_payloads(conn, key, session_cols, message_cols))
            for payload in payloads:
                payload["user_id"] = str(uid)
            if dry_run:
                report.imported += len(payloads)
                continue
            store = _ProfileStore(hermes_home / "profiles" / profile_id, dsn)
            try:
                titles = store.titles()
                for chunk in _chunks(payloads, report):
                    present = store.existing([str(p["id"]) for p in chunk])
                    fresh = [p for p in chunk if str(p["id"]) not in present]
                    report.skipped_existing += len(chunk) - len(fresh)
                    if not fresh:
                        continue
                    _unique_titles(fresh, titles)
                    result = store.store.maintenance.import_sessions(fresh)
                    if not result.ok:
                        report.errors.extend(f"user {uid} profile {profile_id}: {e}" for e in result.errors)
                        continue
                    report.imported += result.imported
                    report.skipped_existing += result.skipped
                    report.detached += result.detached
                    imported_ids = [str(i) for i in result.imported_ids]
                    conn.execute(
                        "DELETE FROM public.kacrm_agent_message_outbox WHERE schema_name = %s AND session_id = ANY(%s)",
                        (store.schema, imported_ids))
                    if {"turn_meta", "message_uid"} <= message_cols:
                        # The SPA's per-turn timing, matched by the message id the import kept.
                        conn.execute(
                            f'INSERT INTO "{store.schema}".kacrm_turn_meta (message_id, session_id, turn_meta) '
                            f'SELECT m.id, m.session_id, a.turn_meta FROM "{store.schema}".messages m '
                            f"JOIN agent_messages a ON a.message_uid = m.message_uid AND a.session_id = m.session_id "
                            f"WHERE a.turn_meta IS NOT NULL AND m.session_id = ANY(%s) ON CONFLICT DO NOTHING",
                            (imported_ids,))
            finally:
                store.close()
    return report


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dsn", default=None, help="CRM database (default: CRM_DATABASE_URL / HERMES_CRM_DATABASE_URL)")
    parser.add_argument("--hermes-home", default=None, help="Hermes home root (default: HERMES_HOME_ROOT or ~/.hermes)")
    parser.add_argument("--hermes-dir", default=str(REPO_ROOT / "hermes"), help="the upgraded Hermes checkout")
    parser.add_argument("--user-id", default=None, help="migrate one legacy user_id only")
    parser.add_argument("--dry-run", action="store_true", help="report what would be imported; write nothing")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    dsn = args.dsn or os.environ.get("CRM_DATABASE_URL") or os.environ.get("HERMES_CRM_DATABASE_URL")
    if not dsn:
        parser.error("no DSN: pass --dsn or set CRM_DATABASE_URL")
    for prefix in ("postgresql+psycopg://", "postgresql+psycopg2://"):
        if dsn.startswith(prefix):
            dsn = "postgresql://" + dsn[len(prefix):]
    hermes_home = Path(args.hermes_home or os.environ.get("HERMES_HOME_ROOT") or Path.home() / ".hermes").expanduser()
    os.environ.setdefault("HERMES_HOME", str(hermes_home))
    for path in (str(REPO_ROOT), str(Path(args.hermes_dir).resolve())):
        if path not in sys.path:
            sys.path.insert(0, path)

    report = migrate(dsn, hermes_home, only_user=args.user_id, dry_run=args.dry_run)
    print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
    return 1 if report.errors else 0


if __name__ == "__main__":
    sys.exit(main())
