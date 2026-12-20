"""Fixtures for the postgres state-store tests.

The pure translator tests always run. Tests that need a database use the ``pg`` fixture, which skips unless
``KACRM_STATE_TEST_DATABASE_URL`` names a disposable PostgreSQL database (e.g.
``postgresql:///kacrm_pgtest?host=/tmp``); each test gets its own schema, dropped afterwards.
"""

from __future__ import annotations

import os
import uuid

import pytest


@pytest.fixture
def pg_dsn() -> str:
    dsn = os.environ.get("KACRM_STATE_TEST_DATABASE_URL", "").strip()
    if not dsn:
        pytest.skip("set KACRM_STATE_TEST_DATABASE_URL to run postgres state-store tests")
    return dsn


@pytest.fixture
def pg(pg_dsn):
    """``(raw psycopg connection, schema)`` with the compat functions installed and ``search_path`` on the schema."""
    psycopg = pytest.importorskip("psycopg")
    from hermes_cloud.app.persistence_pg.compat import ensure_compat
    from hermes_cloud.app.persistence_pg.facade import configure_adapters

    schema = f"kacrm_test_{uuid.uuid4().hex[:12]}"
    raw = psycopg.connect(pg_dsn, autocommit=True, prepare_threshold=None)
    configure_adapters(raw)
    ensure_compat(raw, pg_dsn)
    raw.execute(f'CREATE SCHEMA "{schema}"')
    raw.execute(f'SET search_path TO "{schema}", sqlite_compat, public')
    try:
        yield raw, schema
    finally:
        try:
            raw.rollback()
        except Exception:  # noqa: BLE001
            pass
        raw.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        raw.close()
