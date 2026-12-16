"""The legacy ``agent_sessions`` migration and the cloud's reads over the profile stores (``agent_store``).

Needs a disposable database (``KACRM_STATE_TEST_DATABASE_URL``) and Hermes v1.0 importable (``persistence``)."""

from __future__ import annotations

import json
import sys
import uuid

import pytest


@pytest.fixture
def legacy(pg_dsn, tmp_path, monkeypatch):
    """``(dsn with the legacy schema first on search_path, hermes home, base dsn)``; everything dropped after."""
    psycopg = pytest.importorskip("psycopg")
    pytest.importorskip("persistence_assembly")
    home = tmp_path / "hermes"
    (home / "profiles" / "alice").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    leg = f"kacrm_legacy_{uuid.uuid4().hex[:10]}"
    sep = "&" if "?" in pg_dsn else "?"
    dsn = f"{pg_dsn}{sep}options=-csearch_path%3D{leg},public"
    with psycopg.connect(pg_dsn, autocommit=True) as c:
        c.execute(f"CREATE SCHEMA {leg}")
        c.execute(f"SET search_path TO {leg}, public")
        c.execute("CREATE TABLE users (id int PRIMARY KEY, username text)")
        c.execute("CREATE TABLE profiles (id text PRIMARY KEY, is_default bool, is_active bool)")
        c.execute("""CREATE TABLE agent_sessions (id TEXT PRIMARY KEY, source TEXT NOT NULL, user_id TEXT, model TEXT,
            model_config JSONB, system_prompt TEXT, parent_session_id TEXT REFERENCES agent_sessions(id) ON DELETE SET NULL,
            started_at DOUBLE PRECISION NOT NULL, ended_at DOUBLE PRECISION, end_reason TEXT,
            message_count INTEGER NOT NULL DEFAULT 0, tool_call_count INTEGER NOT NULL DEFAULT 0,
            input_tokens BIGINT NOT NULL DEFAULT 0, output_tokens BIGINT NOT NULL DEFAULT 0,
            cache_read_tokens BIGINT NOT NULL DEFAULT 0, cache_write_tokens BIGINT NOT NULL DEFAULT 0,
            reasoning_tokens BIGINT NOT NULL DEFAULT 0, billing_provider TEXT, billing_base_url TEXT, billing_mode TEXT,
            estimated_cost_usd DOUBLE PRECISION, actual_cost_usd DOUBLE PRECISION, cost_status TEXT, cost_source TEXT,
            pricing_version TEXT, title TEXT, api_call_count BIGINT NOT NULL DEFAULT 0, chat_type TEXT, chat_name TEXT,
            thread_id TEXT, cwd TEXT, git_branch TEXT, git_repo_root TEXT, git_metadata_generation BIGINT NOT NULL DEFAULT 0)""")
        c.execute("""CREATE TABLE agent_messages (id BIGSERIAL PRIMARY KEY,
            session_id TEXT NOT NULL REFERENCES agent_sessions(id) ON DELETE CASCADE, role TEXT NOT NULL, content TEXT,
            tool_call_id TEXT, tool_calls JSONB, tool_name TEXT, timestamp DOUBLE PRECISION NOT NULL, token_count INTEGER,
            finish_reason TEXT, reasoning TEXT, reasoning_details JSONB, codex_reasoning_items JSONB, reasoning_content TEXT,
            codex_message_items JSONB, platform_message_id TEXT, observed INTEGER DEFAULT 0, duration_ms INTEGER,
            turn_meta JSONB, api_content TEXT, display_kind TEXT, display_metadata JSONB, message_uid TEXT,
            absorbed_message_uids JSONB, tool_call_uids JSONB, tool_call_uid TEXT, effect_disposition TEXT)""")
        c.execute("INSERT INTO users VALUES (7, 'alice'), (8, 'bob')")
        c.execute("INSERT INTO profiles VALUES ('alice', true, true)")
        T = 1_760_000_000.0
        def sess(sid, uid, chat_name=None, parent=None, src="api_server", t=T, ended=None):
            c.execute("INSERT INTO agent_sessions (id, source, user_id, model, model_config, started_at, ended_at, chat_name, parent_session_id, input_tokens) "
                      "VALUES (%s,%s,%s,'m1',%s,%s,%s,%s,%s,12)",
                      (sid, src, uid, json.dumps({"temperature": 0.2}), t, ended, chat_name, parent))
        def msg(sid, role, content, t, **kw):
            cols = ["session_id", "role", "content", "timestamp"] + list(kw)
            vals = [sid, role, content, t] + [json.dumps(v) if isinstance(v, (list, dict)) else v for v in kw.values()]
            c.execute(f"INSERT INTO agent_messages ({','.join(cols)}) VALUES ({','.join(['%s']*len(cols))})", vals)
        sess("s1", "7", chat_name="Plan", ended=T + 100)
        msg("s1", "user", "hello plan", T + 1, message_uid="u-1")
        msg("s1", "assistant", None, T + 2, tool_calls=[{"id": "c1", "type": "function", "function": {"name": "crm_search", "arguments": "{}"}}], finish_reason="tool_calls")
        msg("s1", "tool", '{"ok": true}', T + 3, tool_call_id="c1", tool_name="crm_search")
        msg("s1", "assistant", "​hermes-json:" + json.dumps([{"type": "text", "text": "structured answer"}]), T + 4, turn_meta={"total_ms": 1200}, duration_ms=1200, message_uid="u-4")
        msg("s1", "user", "summary carrier", T + 5, display_kind="hidden")
        sess("s2", "7", parent="s1", t=T + 200)
        msg("s2", "user", "child question", T + 201)
        sess("s3", "7", chat_name="Plan", src="feishu", t=T + 300)
        msg("s3", "user", "feishu hi", T + 301)
        msg("s3", "assistant", "feishu reply", T + 302)
        sess("utility-x", "7", t=T + 400)
        msg("utility-x", "user", "util", T + 401)
        sess("s4", "8", t=T)
        sess("s5", "abc", t=T)

    try:
        yield dsn, home, pg_dsn
    finally:
        with psycopg.connect(pg_dsn, autocommit=True) as c:
            c.execute(f"DROP SCHEMA IF EXISTS {leg} CASCADE")
            for (sch,) in c.execute("SELECT schema_name FROM public.kacrm_state_stores WHERE profile_path LIKE %s",
                                    (str(home) + "%",)).fetchall():
                c.execute(f'DROP SCHEMA IF EXISTS "{sch}" CASCADE')
                c.execute("DELETE FROM public.kacrm_state_stores WHERE schema_name = %s", (sch,))
                c.execute("DELETE FROM public.kacrm_agent_message_outbox WHERE schema_name = %s", (sch,))


def _migrate_module():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "scripts" / "migrate_agent_sessions_to_profile_stores.py"
    spec = importlib.util.spec_from_file_location("kacrm_migrate_agent_sessions", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their module by name
    spec.loader.exec_module(module)
    return module


def test_migration_and_store_reads(legacy):
    psycopg = pytest.importorskip("psycopg")
    from psycopg.rows import dict_row

    dsn, HOME, BASE = legacy
    mig = _migrate_module()
    rep = mig.migrate(dsn, HOME)
    assert rep.imported == 4 and not rep.errors, rep.as_dict()
    assert rep.unmapped == {"8": 1, "abc": 1}
    rep2 = mig.migrate(dsn, HOME)
    assert rep2.imported == 0 and rep2.skipped_existing == 4

    from crm.db import DbWrapper
    from hermes_cloud.app import agent_store

    with psycopg.connect(BASE, row_factory=dict_row) as conn:
        db = DbWrapper(conn)
        schemas = agent_store.profile_schemas(db, HOME / "profiles", ["alice", "ghost"])
        assert list(schemas) == ["alice"]
        sch = schemas["alice"]
        by = {r["id"]: r for r in db.fetchall(
            f'SELECT id, title, parent_session_id, user_id FROM "{sch}".sessions')}
        assert by["s1"]["title"] == "Plan" and by["s3"]["title"] == "Plan (s3)"
        assert by["s2"]["parent_session_id"] == "s1" and by["s1"]["user_id"] == "7"
        uids = [r["message_uid"] for r in db.fetchall(
            f'SELECT message_uid FROM "{sch}".messages WHERE session_id = %s ORDER BY id', ("s1",))]
        assert uids[0] == "u-1"
        # Already in the Interaction Log: the import queued nothing.
        assert db.fetchone("SELECT count(*) AS n FROM public.kacrm_agent_message_outbox WHERE schema_name = %s",
                           (sch,))["n"] == 0
        assert list(agent_store.turn_meta_for(db, sch, ["s1"]).values()) == [{"total_ms": 1200}]

        inbox = agent_store.list_inbox(db, schemas, sources=["api_server", "feishu"])
        assert [r["id"] for r in inbox] == ["s3", "s2", "s1"]
        s1 = inbox[2]
        assert (s1["first_user_content"], s1["last_content"]) == ("hello plan", "structured answer")
        assert agent_store.find_session_profile(db, schemas, "s3") == "alice"
        assert agent_store.find_session_profile(db, schemas, "s4") is None

        # A live write through the store queues the rows and records the turn's timing.
        from hermes_cloud.app.persistence_pg.backend import PgBackend
        from persistence.conversation.messages import NewMessage
        from persistence_assembly import profile_scope

        scope = profile_scope(home=HOME / "profiles" / "alice")
        backend = PgBackend({scope.hermes_home_key: scope.profile_dir / "state.db"}, dsn=BASE)
        try:
            store = backend.open(scope)
            assert store.holder().schema == sch
            store.messages.append("s3", NewMessage(role="user", content="new live question"))
            store.messages.append("s3", NewMessage(role="assistant", content="new live answer"))
            assert store.messages.set_turn_meta("s3", {"total_ms": 900, "api_calls": 1}) is True
        finally:
            backend.close()
        assert list(agent_store.turn_meta_for(db, sch, ["s3"]).values()) == [{"total_ms": 900, "api_calls": 1}]

        emitted = []
        # The shared outbox may also hold rows of stores other tests dropped: those are taken and skipped.
        while agent_store.drain_outbox(
                db, owner_of={"alice": "7"}.get, emit=lambda **kw: emitted.append(kw),
                profile_of_schema=agent_store.schema_profiles(db, HOME / "profiles").get):
            pass
        emitted = [e for e in emitted if e["source"] == "agent:alice:hermes"]
        assert [e["content"]["text"] for e in emitted] == ["new live question", "new live answer"]
        assert emitted[0]["actors"] == [{"type": "agent", "name": "hermes", "profile_id": "alice"},
                                        {"type": "user", "id": 7}]
        assert db.fetchone("SELECT count(*) AS n FROM public.kacrm_agent_message_outbox WHERE schema_name = %s",
                           (sch,))["n"] == 0


def test_content_text_reads_structured_content():
    from hermes_cloud.app.agent_store import content_text, decode_content

    stored = "\uffffjson:" + json.dumps([{"type": "text", "text": "a"}, {"type": "image_url"}, "b"])
    assert decode_content(stored)[0] == {"type": "text", "text": "a"}
    assert content_text(stored) == "a\nb"
    assert content_text(None) == "" and content_text("plain") == "plain"
