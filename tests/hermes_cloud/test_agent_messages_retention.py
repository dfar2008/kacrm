"""Agent transcript retention — Charter §一原语 ①.

Since Hermes v1.0 the transcripts live in each profile's own store and every gateway prunes its served
profiles' ended sessions itself (``sessions.auto_prune`` / ``sessions.retention_days``). The cloud seeds those
settings (``profile_manager._ensure_agent_state_config``); the old celery task is a no-op kept for queued
messages.
"""

from __future__ import annotations

import pytest


def test_retired_celery_task_is_a_noop():
    from hermes_cloud.app.celery_app import agent_messages_retention

    out = agent_messages_retention()
    assert out["skipped"] is True
    assert out["deleted_sessions"] == 0 and out["deleted_messages"] == 0


def test_beat_no_longer_schedules_retention():
    from hermes_cloud.app import celery_app

    tasks = {entry["task"] for entry in celery_app.app.conf.beat_schedule.values()}
    assert "hermes_cloud.app.celery_app.agent_messages_retention" not in tasks


@pytest.fixture
def clean_env(monkeypatch):
    for var in ("KACRM_AGENT_STATE_PROVIDER", "HERMES_AGENT_MESSAGES_RETENTION_DAYS"):
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


def test_profile_config_defaults_to_postgres_and_90_days(clean_env):
    from hermes_cloud.app.profile_manager import _ensure_agent_state_config

    cfg = _ensure_agent_state_config({})
    assert cfg["persistence"] == {"provider": "postgres"}
    assert cfg["sessions"] == {"auto_prune": True, "retention_days": 90}


def test_profile_config_keeps_users_retention_when_env_unset(clean_env):
    from hermes_cloud.app.profile_manager import _ensure_agent_state_config

    cfg = _ensure_agent_state_config({"sessions": {"auto_prune": False, "retention_days": 30},
                                      "persistence": {"provider": "sqlite", "postgres": {"dsn": "x"}}})
    assert cfg["sessions"] == {"auto_prune": False, "retention_days": 30}
    # The provider is the cloud's to decide; other persistence keys stay.
    assert cfg["persistence"] == {"provider": "postgres", "postgres": {"dsn": "x"}}


def test_env_retention_wins_and_zero_disables(clean_env):
    from hermes_cloud.app.profile_manager import _ensure_agent_state_config

    clean_env.setenv("HERMES_AGENT_MESSAGES_RETENTION_DAYS", "30")
    assert _ensure_agent_state_config({})["sessions"] == {"auto_prune": True, "retention_days": 30}
    clean_env.setenv("HERMES_AGENT_MESSAGES_RETENTION_DAYS", "0")
    assert _ensure_agent_state_config({"sessions": {"retention_days": 30}})["sessions"]["auto_prune"] is False


def test_sqlite_rollback_switch(clean_env):
    from hermes_cloud.app.profile_manager import _ensure_agent_state_config

    clean_env.setenv("KACRM_AGENT_STATE_PROVIDER", "sqlite")
    assert _ensure_agent_state_config({})["persistence"]["provider"] == "sqlite"
