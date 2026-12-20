"""KaCRM's postgres state store for Hermes (``persistence.provider: postgres``).

Upstream Hermes keeps each profile's agent state (sessions, transcripts, usage, admissions ...) in a SQLite
``state.db``. KaCRM keeps every piece of customer data in its one PostgreSQL database, so this package runs
upstream's own SQLite repositories against postgres: ``sqltranslate`` rewrites their SQL, ``facade`` gives
them a ``sqlite3``-shaped connection, ``schema`` derives each profile's postgres schema from upstream's
SQLite schema, and ``holder`` / ``backend`` plug that into upstream's persistence assembly
(``hermes-patches/40-...`` registers the provider).

Importing this package touches nothing; ``PgBackend`` imports the Hermes persistence packages on first use.
"""

from __future__ import annotations

from typing import Any

__all__ = ["PgBackend", "resolve_dsn", "PROVIDER"]

PROVIDER = "postgres"


def __getattr__(name: str) -> Any:
    if name in ("PgBackend", "resolve_dsn"):
        from . import backend

        return getattr(backend, name)
    raise AttributeError(name)
