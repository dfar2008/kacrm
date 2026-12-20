"""Feishu's native WS dispatcher isolates multiplexed loops and ping settings.

Each worker registers its own loop/connect kwargs in the native thread-local
state; the process-wide install must be idempotent and preserve SDK globals
for callers outside a WS worker.

Moved from ``hermes/tests/gateway`` when Feishu left Hermes core (v1.0); runs
against KaCRM's patched plugin copy. Upstream's dispatcher now routes a bare URI
through ``_connect_with_ip_failover`` (a coroutine), so connects are awaited and
use a literal IP to skip DNS failover deterministically.
"""
from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest
from kacrm_channel_plugins.feishu import adapter as feishu

_URI = "wss://127.0.0.1/ws"


@pytest.fixture
def ws_module(monkeypatch):
    # Exercise installation without touching the real SDK singleton.
    monkeypatch.setattr(feishu, "_WS_ISOLATION_INSTALLED", False)
    monkeypatch.setattr(feishu, "_ws_isolation_state", threading.local())
    loop = asyncio.new_event_loop()

    class Websockets:
        async def connect(self, *args, **kwargs):
            return ("connected", args, kwargs)

        def some_other_attr(self):
            return "delegated"

    class Client:
        async def _receive_message_loop(self):
            return None

    # A single literal IP makes ``_connect_with_ip_failover`` pass straight through.
    module = SimpleNamespace(loop=loop, websockets=Websockets(), Client=Client)
    try:
        yield module
    finally:
        loop.close()


def test_install_routes_loop_and_preserves_websocket_module(ws_module):
    fallback, websockets = ws_module.loop, ws_module.websockets
    feishu._install_lark_ws_isolation(ws_module)
    assert ws_module.loop.create_task.__self__ is fallback
    assert ws_module.websockets is websockets
    assert ws_module.websockets.some_other_attr() == "delegated"


def test_install_is_idempotent(ws_module):
    feishu._install_lark_ws_isolation(ws_module)
    loop = ws_module.loop
    connect = ws_module.websockets.connect
    receive = ws_module.Client._receive_message_loop
    feishu._install_lark_ws_isolation(ws_module)
    assert ws_module.loop is loop
    assert ws_module.websockets.connect is connect
    assert ws_module.Client._receive_message_loop is receive


def test_loop_and_ping_dispatch_resolve_calling_threads_state(ws_module):
    feishu._install_lark_ws_isolation(ws_module)
    results, errors = {}, []
    barrier = threading.Barrier(2, timeout=3)

    def worker(tag, interval):
        loop = asyncio.new_event_loop()
        feishu._ws_isolation_state.loop = loop
        feishu._ws_isolation_state.connect_kwargs = {"ping_interval": interval, "ping_timeout": interval + 1}
        try:
            barrier.wait()
            resolved = ws_module.loop.create_task.__self__
            kwargs = loop.run_until_complete(ws_module.websockets.connect(_URI))[2]
            results[tag] = (id(resolved), id(loop), kwargs)
        except BaseException as exc:
            errors.append(exc)
        finally:
            del feishu._ws_isolation_state.loop
            del feishu._ws_isolation_state.connect_kwargs
            loop.close()

    threads = [threading.Thread(target=worker, args=("A", 11)), threading.Thread(target=worker, args=("B", 22))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert not any(thread.is_alive() for thread in threads)
    assert not errors
    assert results["A"][0] == results["A"][1]
    assert results["B"][0] == results["B"][1]
    assert results["A"][0] != results["B"][0]
    assert results["A"][2] == {"ping_interval": 11, "ping_timeout": 12}
    assert results["B"][2] == {"ping_interval": 22, "ping_timeout": 23}


def test_connect_preserves_explicit_ping_and_no_worker_defaults(ws_module):
    feishu._install_lark_ws_isolation(ws_module)
    connect = ws_module.websockets.connect
    assert asyncio.run(connect(_URI))[2] == {}
    feishu._ws_isolation_state.connect_kwargs = {"ping_interval": 11, "ping_timeout": 22}
    try:
        assert asyncio.run(connect(_URI))[2] == {"ping_interval": 11, "ping_timeout": 22}
        assert asyncio.run(connect(_URI, ping_interval=99))[2] == {"ping_interval": 99, "ping_timeout": 22}
    finally:
        feishu._ws_isolation_state.connect_kwargs = None
