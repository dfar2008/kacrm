"""KaCRM's reads over the agents' conversation stores.

Since Hermes v1.0 every profile keeps its sessions and transcripts in its own store; with
``persistence.provider: postgres`` (``persistence_pg``) that store is one postgres schema per profile in the CRM's
database, listed in ``public.kacrm_state_stores``. The cloud reads those schemas directly for what spans profiles
(the inbox, ownership checks, the Interaction Log outbox); a change to one conversation (rename, delete, the
transcript projection) goes through the profile's gateway, which owns the store's rules.

Nothing here writes upstream's tables.
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
import re
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

__all__ = [
    "INBOX_EXCLUDED_PREFIXES", "decode_content", "content_text", "profile_schemas", "list_inbox",
    "find_session_profile", "schema_profiles", "turn_meta_for", "drain_outbox",
]

# Utility and cron sessions (run_utility_skill, daily-brief jobs, generators) are system-driven, not
# conversations; the inbox leaves them out.
INBOX_EXCLUDED_PREFIXES = ("utility-", "daily_brief-", "record_question-", "brief_generator-", "question_generator-")

# A postgres TEXT cannot hold NUL: the store keeps upstream's ``\x00json:`` content marker as ``￿json:``.
_JSON_PREFIXES = ("￿json:", "\x00json:")
_SCHEMA_RE = re.compile(r"^kacrm_state_[a-z0-9_]+$")


def _quoted(schema: str) -> str:
    if not _SCHEMA_RE.match(schema):
        raise ValueError(f"not a KaCRM state schema: {schema!r}")
    return f'"{schema}"'


def decode_content(content: Any) -> Any:
    """A stored ``content`` as the agent wrote it: structured content (a list of parts) comes back as a list."""
    if isinstance(content, str):
        for prefix in _JSON_PREFIXES:
            if content.startswith(prefix):
                try:
                    return json.loads(content[len(prefix):])
                except (TypeError, ValueError):
                    return content
    return content


def content_text(content: Any) -> str:
    """The readable text of a stored ``content``: the text parts of structured content, joined."""
    value = decode_content(content)
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for part in value:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, Mapping) and isinstance(part.get("text"), str):
                parts.append(part["text"])
        return "\n".join(p for p in parts if p)
    if isinstance(value, Mapping) and isinstance(value.get("text"), str):
        return value["text"]
    return ""


def _json_or_none(value: Any) -> Any:
    if value is None or not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except ValueError:
        return value


def _registry_exists(db) -> bool:
    row = db.fetchone("SELECT to_regclass('public.kacrm_state_stores') IS NOT NULL AS present")
    return bool(row and row.get("present"))


def profile_schemas(db, profiles_root: Path, profile_ids: Iterable[str]) -> dict[str, str]:
    """``{profile_id: schema}`` for the profiles under ``profiles_root`` that have a postgres store."""
    wanted = {str(Path(profiles_root) / str(pid)): str(pid) for pid in profile_ids if pid}
    if not wanted or not _registry_exists(db):
        return {}
    rows = db.fetchall(
        "SELECT schema_name, profile_path FROM public.kacrm_state_stores WHERE profile_path = ANY(%s)",
        (list(wanted),),
    ) or []
    out: dict[str, str] = {}
    for row in rows:
        pid = wanted.get(str(row["profile_path"]))
        schema = str(row["schema_name"])
        if pid is not None and _SCHEMA_RE.match(schema) and _schema_exists(db, schema):
            out[pid] = schema
    return out


def schema_profiles(db, profiles_root: Path) -> dict[str, str]:
    """``{schema: profile_id}`` of every registered store whose home is a profile under ``profiles_root``."""
    if not _registry_exists(db):
        return {}
    root = str(Path(profiles_root))
    rows = db.fetchall("SELECT schema_name, profile_path FROM public.kacrm_state_stores") or []
    out: dict[str, str] = {}
    for row in rows:
        path = Path(str(row["profile_path"]))
        if str(path.parent) == root and _SCHEMA_RE.match(str(row["schema_name"])):
            out[str(row["schema_name"])] = path.name
    return out


def _schema_exists(db, schema: str) -> bool:
    row = db.fetchone("SELECT to_regclass(%s) IS NOT NULL AS present", (f'"{schema}".sessions',))
    return bool(row and row.get("present"))


def list_inbox(db, schemas: Mapping[str, str], *, sources: Sequence[str],
               excluded_prefixes: Sequence[str] = INBOX_EXCLUDED_PREFIXES, include_archived: bool = False,
               limit: int = 200) -> list[dict[str, Any]]:
    """The inbox rows of the given profile stores, most recently active first.

    One row per conversation: compression segments (``end_reason = 'compression'``) are left out for their
    continuation, as are hidden rows and, unless ``include_archived``, archived ones. ``first_user_content`` and
    ``last_content`` are the readable text of the first user turn and the latest non-empty turn, bookkeeping
    rows (``display_kind`` set) left out."""
    if not schemas:
        return []
    parts: list[str] = []
    params: list[Any] = []
    for pid, schema in sorted(schemas.items()):
        q = _quoted(schema)
        excluded = " ".join("AND s.id NOT LIKE %s" for _ in excluded_prefixes)
        archived = "" if include_archived else "AND s.archived = 0"
        parts.append(f"""
            SELECT %s AS profile_id, s.id, s.source, s.started_at, s.ended_at, s.last_activity_at,
                   s.message_count, s.title, s.archived, s.pinned, s.thread_id,
                   fu.content AS first_user_content, lm.content AS last_content, lm.ts AS last_ts
              FROM {q}.sessions s
              LEFT JOIN LATERAL (
                  SELECT content FROM {q}.messages
                   WHERE session_id = s.id AND role = 'user' AND active = 1
                     AND (display_kind IS NULL OR display_kind = '')
                   ORDER BY timestamp, id LIMIT 1
              ) fu ON true
              LEFT JOIN LATERAL (
                  SELECT content, timestamp AS ts FROM {q}.messages
                   WHERE session_id = s.id AND role IN ('user', 'assistant') AND active = 1
                     AND content IS NOT NULL AND content <> ''
                     AND (display_kind IS NULL OR display_kind = '')
                   ORDER BY timestamp DESC, id DESC LIMIT 1
              ) lm ON true
             WHERE s.source = ANY(%s) AND s.hidden = 0 {archived}
               AND COALESCE(s.end_reason, '') <> 'compression' {excluded}""")
        params.extend([pid, list(sources), *(f"{prefix}%" for prefix in excluded_prefixes)])
    sql = ("SELECT * FROM (" + " UNION ALL ".join(parts) + ") inbox "
           "ORDER BY COALESCE(last_ts, last_activity_at, ended_at, started_at) DESC LIMIT %s")
    params.append(int(limit))
    rows = db.fetchall(sql, tuple(params)) or []
    out = []
    for row in rows:
        item = dict(row)
        item["first_user_content"] = content_text(item.get("first_user_content"))
        item["last_content"] = content_text(item.get("last_content"))
        item["last_active_ts"] = next((float(v) for v in (item.get("last_ts"), item.get("last_activity_at"),
                                                           item.get("ended_at"), item.get("started_at"))
                                       if v is not None), None)
        out.append(item)
    return out


def find_session_profile(db, schemas: Mapping[str, str], session_id: str) -> Optional[str]:
    """The profile among ``schemas`` whose store holds ``session_id``, or None."""
    for pid, schema in sorted(schemas.items()):
        row = db.fetchone(f"SELECT 1 AS hit FROM {_quoted(schema)}.sessions WHERE id = %s", (str(session_id),))
        if row is not None:
            return pid
    return None


def turn_meta_for(db, schema: str, session_ids: Sequence[str]) -> dict[int, Any]:
    """``{message_id: turn_meta}`` recorded for the given sessions (``messages.set_turn_meta``)."""
    if not session_ids:
        return {}
    present = db.fetchone("SELECT to_regclass(%s) IS NOT NULL AS present", (f'"{schema}".kacrm_turn_meta',))
    if not (present and present.get("present")):
        return {}
    rows = db.fetchall(
        f"SELECT message_id, turn_meta FROM {_quoted(schema)}.kacrm_turn_meta WHERE session_id = ANY(%s)",
        (list(session_ids),),
    ) or []
    return {int(r["message_id"]): _json_or_none(r["turn_meta"]) for r in rows}


# ── Interaction Log outbox ───────────────────────────────────────────────────────────────────────────────────


def _messages_exist(db, schema: str) -> bool:
    row = db.fetchone("SELECT to_regclass(%s) IS NOT NULL AS present", (f'"{schema}".messages',))
    return bool(row and row.get("present"))


def _outbox_exists(db) -> bool:
    row = db.fetchone("SELECT to_regclass('public.kacrm_agent_message_outbox') IS NOT NULL AS present")
    return bool(row and row.get("present"))


def _interaction_body(row: Mapping[str, Any]) -> dict[str, Any]:
    text = content_text(row.get("content"))
    body: dict[str, Any] = {
        "session_id": str(row["session_id"]),
        "message_id": str(row["id"]),
        "role": row["role"],
        # The Interaction Log requires text; tool-call-only turns carry their payload in tool_calls.
        "text": text if text != "" else "[no text]",
    }
    for key in ("tool_calls", "reasoning_details"):
        value = _json_or_none(row.get(key))
        if value:
            body[key] = value
    for key in ("tool_call_id", "tool_name", "reasoning", "finish_reason", "display_kind"):
        if row.get(key):
            body[key] = row[key]
    if isinstance(row.get("token_count"), int):
        body["tokens"] = {"input": row["token_count"]}
    return body


def drain_outbox(db, *, owner_of: Callable[[str], Optional[str]], emit: Callable[..., Any],
                 profile_of_schema: Callable[[str], Optional[str]], batch: int = 200) -> int:
    """Turn queued transcript rows into ``agent.message`` interactions, oldest first; returns how many were taken.

    ``profile_of_schema`` maps a store schema to its profile id and ``owner_of`` a profile id to its owner's
    cloud user id (the Interaction Log's user actor). Rows are claimed with ``FOR UPDATE SKIP LOCKED`` inside
    one transaction, so concurrent drainers never emit a row twice; a row whose message is gone is dropped."""
    if not _outbox_exists(db):
        return 0
    taken = 0
    with db.transaction():
        claimed = db.fetchall(
            "SELECT schema_name, message_id, session_id FROM public.kacrm_agent_message_outbox "
            "ORDER BY enqueued_at, message_id LIMIT %s FOR UPDATE SKIP LOCKED",
            (int(batch),),
        ) or []
        for item in claimed:
            schema = str(item["schema_name"])
            taken += 1
            db.execute(
                "DELETE FROM public.kacrm_agent_message_outbox WHERE schema_name = %s AND message_id = %s",
                (schema, item["message_id"]), commit=False,
            )
            # A store dropped since (a deleted profile) leaves nothing to emit.
            if not _SCHEMA_RE.match(schema) or not _messages_exist(db, schema):
                continue
            row = db.fetchone(
                f"SELECT id, session_id, role, content, tool_calls, tool_call_id, tool_name, reasoning, "
                f"reasoning_details, finish_reason, token_count, timestamp, display_kind "
                f"FROM {_quoted(schema)}.messages WHERE id = %s",
                (item["message_id"],),
            )
            if row is None or row.get("display_kind") == "hidden":
                continue
            profile_id = profile_of_schema(schema) or "0"
            actors: list[dict[str, Any]] = [{"type": "agent", "name": "hermes", "profile_id": profile_id}]
            owner = owner_of(profile_id) if profile_id != "0" else None
            if owner is not None and str(owner).isdigit():
                actors.append({"type": "user", "id": int(owner)})
            try:
                occurred_at = _dt.datetime.fromtimestamp(float(row["timestamp"]), tz=_dt.timezone.utc)
            except (TypeError, ValueError, OverflowError):
                occurred_at = None
            # One row the Interaction Log refuses is logged and dropped, not retried with its whole batch.
            db.execute("SAVEPOINT kacrm_outbox_row", commit=False)
            try:
                emit(kind="agent.message", actors=actors, subjects=[], content=_interaction_body(row),
                     source=f"agent:{profile_id}:hermes", occurred_at=occurred_at, db=db)
            except Exception as exc:  # noqa: BLE001 - the transcript row itself is already stored
                db.execute("ROLLBACK TO SAVEPOINT kacrm_outbox_row", commit=False)
                logger.warning("agent_message_emit_failed schema=%s message=%s err=%r",
                               schema, item["message_id"], exc)
            else:
                db.execute("RELEASE SAVEPOINT kacrm_outbox_row", commit=False)
    return taken
