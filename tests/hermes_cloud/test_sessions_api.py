"""``/api/sessions`` — Charter §定律 4 single-source reads.

The inbox reads the caller's profile stores (Hermes v1.0 persistence, one postgres schema per profile, through
``agent_store``). These tests pin:

* Auth required.
* Empty store → empty list.
* Inbox rows surface in the response shape the SPA expects (id/title/preview/source/message_count/updated_at).
* A session no profile of the caller holds is a 404 for rename/delete and empty for messages.
"""
from __future__ import annotations

import datetime as dt
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from hermes_cloud.app.config import AppConfig
from hermes_cloud.app.main import create_app


@pytest.fixture
def client():
    app = create_app(AppConfig(api_keys={"test-key": "1"}))
    return TestClient(app)


def _mock_db_session(*, session_rows=None):
    """Patch crm.db.db_session so list_sessions' ``agent_sessions``
    query returns the supplied rows."""
    fake_db = MagicMock()
    fake_db.fetchall.return_value = session_rows or []
    cm = MagicMock()
    cm.__enter__ = MagicMock(return_value=fake_db)
    cm.__exit__ = MagicMock(return_value=False)
    return patch("hermes.crm.db.db_session", return_value=cm)


def test_sessions_requires_auth(client):
    resp = client.get("/api/sessions")
    assert resp.status_code == 401


def test_sessions_empty_returns_empty_list(client):
    """``agent_sessions`` empty → []."""
    with _mock_db_session():
        resp = client.get("/api/sessions",
                          headers={"Authorization": "Bearer test-key"})
    assert resp.status_code == 200
    assert resp.json()["data"] == []


def test_sessions_surfaces_agent_session_rows(client):
    """An inbox row of the caller's profile store surfaces in the SPA response shape."""
    rows = [{
        "profile_id": "u1", "id": "agent-sess-1", "source": "api_server", "started_at": 1777111200.0,
        "ended_at": None, "last_activity_at": None, "message_count": 5, "title": None, "archived": 0, "pinned": 0,
        "thread_id": None, "first_user_content": "hello there", "last_content": "final reply",
        "last_ts": 1777113000.0, "last_active_ts": 1777113000.0,
    }]
    client.app.state.profile_store = MagicMock(list_profiles=MagicMock(return_value=[MagicMock(id="u1")]))
    with _mock_db_session(), \
            patch("hermes_cloud.app.agent_store.profile_schemas", return_value={"u1": "kacrm_state_u1_x"}) as schemas, \
            patch("hermes_cloud.app.agent_store.list_inbox", return_value=rows) as inbox:
        resp = client.get("/api/sessions",
                          headers={"Authorization": "Bearer test-key"})
    assert resp.status_code == 200
    assert list(schemas.call_args.args[2]) == ["u1"]
    assert inbox.call_args.args[1] == {"u1": "kacrm_state_u1_x"}
    data = resp.json()["data"]
    assert len(data) == 1
    row = data[0]
    assert row["id"] == "agent-sess-1"
    # ``api_server`` (hermes' OpenAI-compat HTTP server) normalizes to the
    # SPA-facing ``web`` surface.
    assert row["source"] == "web"
    assert row["message_count"] == 5
    assert row["title"] == "hello there"
    assert row["preview"] == "final reply"
    assert row["updated_at"].startswith("2026-04-25T10:30")
    assert row["profile_id"] == "u1"


@pytest.mark.parametrize("method", ["patch", "delete"])
def test_change_of_a_session_no_profile_of_the_caller_holds_is_404(client, method):
    with _mock_db_session(), \
            patch("hermes_cloud.app.agent_store.profile_schemas", return_value={"u1": "kacrm_state_u1_x"}), \
            patch("hermes_cloud.app.agent_store.find_session_profile", return_value=None):
        kwargs = {"json": {"title": "x"}} if method == "patch" else {}
        resp = getattr(client, method)("/api/sessions/other-users-session",
                                       headers={"Authorization": "Bearer test-key"}, **kwargs)
    assert resp.status_code == 404


def test_messages_of_a_session_no_profile_of_the_caller_holds_are_empty(client):
    with _mock_db_session(), \
            patch("hermes_cloud.app.agent_store.profile_schemas", return_value={}), \
            patch("hermes_cloud.app.agent_store.find_session_profile", return_value=None):
        resp = client.get("/api/sessions/other-users-session/messages",
                          headers={"Authorization": "Bearer test-key"})
    assert resp.status_code == 200
    assert resp.json()["data"] == []


def test_sessions_db_unavailable_returns_empty(client):
    """CRM DB down: warn + return []. Does not 500.

    (fail-fast Gate 1 in commit 11 will prevent boot if PG is unreachable
    in production, but the endpoint itself stays defensive.)"""
    cm = MagicMock()
    cm.__enter__ = MagicMock(side_effect=RuntimeError("CRM DB down"))
    cm.__exit__ = MagicMock(return_value=False)
    with patch("hermes.crm.db.db_session", return_value=cm):
        resp = client.get("/api/sessions",
                          headers={"Authorization": "Bearer test-key"})
    assert resp.status_code == 200
    assert resp.json()["data"] == []
