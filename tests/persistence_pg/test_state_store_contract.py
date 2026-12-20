"""Contract: the KaCRM postgres state store must stay wired into upstream Hermes.

WHY THIS EXISTS
---------------
From v1.0 Hermes persists through ``persistence_assembly.open_persistence`` and
a set of repositories. KaCRM's ``persistence.provider: postgres``
(``hermes_cloud.app.persistence_pg``) runs upstream's SQLite repositories
unchanged and swaps only the backend and holder underneath them:
``PgBackend(SQLiteBackend)`` and ``PgStoreHolder(StoreHolder)``.

That design removes the old ``PgSessionDB`` signature-drift bug class, but it
brings a different one. The PG classes override private methods of upstream
classes. If an upgrade renames or re-signs one of those methods, the override
silently stops being called and upstream's SQLite-file code runs against a
store that has no file. These tests fail at upgrade time instead:

* every method PG overrides must still exist on the upstream base, with every
  parameter the base declares still accepted by the override;
* the provider seam (patch 40) must still route ``postgres`` to ``PgBackend``;
* the per-turn timing hook (``messages.set_turn_meta``) must still be attached
  by the backend and still be looked up by the gateway.

Pure import/signature checks: no database needed.
"""
from __future__ import annotations

import inspect

import pytest

# PG-only helpers: methods the PG classes add for their own use. Everything
# else they define overrides an upstream method and must stay aligned with it.
_PG_ONLY = {
    "PgBackend": {"schema_for"},
    "PgStoreHolder": {
        "_schema_changed",
        "_connect",
        "_writer",
        "_return_read_conn",
        "_drop_writer_locked",
        "_physical_close",
    },
}


def _pg_classes():
    from hermes_cloud.app.persistence_pg.backend import PgBackend
    from hermes_cloud.app.persistence_pg.holder import PgStoreHolder
    from persistence.sqlite._backend import SQLiteBackend
    from persistence.sqlite._holder import StoreHolder

    return [(PgBackend, SQLiteBackend), (PgStoreHolder, StoreHolder)]


def _own_methods(cls) -> dict:
    out = {}
    for name, value in vars(cls).items():
        if name.startswith("__") and name != "__init__":
            continue
        if isinstance(value, (staticmethod, classmethod)):
            value = value.__func__
        if inspect.isfunction(value):
            out[name] = value
    return out


def _unwrap(fn):
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


@pytest.mark.parametrize("pair", _pg_classes(), ids=lambda p: p[0].__name__)
def test_pg_overrides_still_exist_upstream(pair):
    """An override whose upstream method is gone is dead code: upstream's own
    (file-based) path now runs on the postgres store. Re-home the override to
    the new upstream method, or list it in ``_PG_ONLY`` if it is a helper."""
    cls, base = pair
    allowed = _PG_ONLY[cls.__name__]
    orphaned = sorted(n for n in _own_methods(cls) if n not in allowed and not hasattr(base, n))
    assert not orphaned, (
        f"{cls.__name__} overrides methods {base.__module__}.{base.__name__} no longer has: {orphaned}"
    )
    stale = sorted(n for n in allowed if n in _own_methods(cls) and hasattr(base, n))
    assert not stale, (
        f"{cls.__name__}: upstream now defines {stale}; the PG version overrides it — check the semantics "
        "match and remove it from _PG_ONLY"
    )


@pytest.mark.parametrize("pair", _pg_classes(), ids=lambda p: p[0].__name__)
def test_pg_overrides_accept_upstream_parameters(pair):
    """Upstream callers pass the base signature. A parameter the base declares
    that the override cannot accept raises TypeError at runtime."""
    cls, base = pair
    drift = {}
    for name, fn in _own_methods(cls).items():
        base_fn = getattr(base, name, None)
        if base_fn is None or not callable(base_fn):
            continue
        try:
            pg_sig = inspect.signature(_unwrap(fn))
            base_sig = inspect.signature(_unwrap(base_fn))
        except (TypeError, ValueError):
            continue
        pg_params = pg_sig.parameters
        if any(p.kind is p.VAR_KEYWORD for p in pg_params.values()):
            continue
        missing = [
            p.name
            for p in base_sig.parameters.values()
            if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY) and p.name not in pg_params
        ]
        if missing:
            drift[name] = missing
    assert not drift, (
        f"{cls.__name__} overrides no longer accept upstream parameters: "
        + "; ".join(f"{m}() missing {p}" for m, p in drift.items())
    )


def test_provider_seam_routes_postgres_to_pg_backend():
    import persistence_assembly as pa

    assert "postgres" in pa._KNOWN_PROVIDERS, "patch 40 dropped: postgres is not a known persistence provider"
    src = inspect.getsource(pa._assemble)
    assert 'provider == "postgres"' in src and "PgBackend" in src, "_assemble no longer builds PgBackend"


def test_turn_meta_hook_attached_and_consumed():
    from hermes_cloud.app.persistence_pg import backend

    assert "set_turn_meta" in inspect.getsource(backend.PgBackend.open)
    import gateway.run_turn_persistence as persistence_mod
    import gateway.platforms.api_server_openai_routes as routes

    for mod in (persistence_mod, routes):
        assert "set_turn_meta" in inspect.getsource(mod), f"{mod.__name__} no longer records turn timing"
