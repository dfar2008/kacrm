"""Multiplex executor isolation for the Feishu adapter.

Under single-process multiplex (N profiles share one process and one default
asyncio thread pool), the Feishu WebSocket receive loop is *permanently*
blocking. If it ran on the default executor (``run_in_executor(None, ...)``),
N Feishu profiles would pin N default-pool threads forever and starve every
other consumer of that pool.

KaCRM used to patch in an adapter-owned ``_ws_executor``. Upstream (v1.0
catalog plugin) now runs the receive loop — and every blocking SDK call — on
an adapter-owned ``_sdk_executor``, so these tests guard the KaCRM requirement
against the upstream mechanism: one pool per adapter (= per profile), never
the default executor, shut down on disconnect.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from kacrm_channel_plugins.feishu import adapter as feishu


def _adapter():
    from gateway.config import PlatformConfig
    return feishu.FeishuAdapter(PlatformConfig(extra={"app_id": "cli_test", "app_secret": "secret"}))


class _FakeLoop:
    """Loop stand-in that records the executor passed to ``run_in_executor``."""

    def __init__(self):
        self.captured_executor = "UNSET"

    def is_closed(self):
        return False

    def run_in_executor(self, executor, func, *args):
        self.captured_executor = executor
        fut = asyncio.get_event_loop().create_future()
        fut.set_result(None)
        return fut


def test_sdk_executor_is_adapter_owned_pool():
    first, second = _adapter(), _adapter()
    try:
        executor = first._get_sdk_executor()
        assert isinstance(executor, concurrent.futures.ThreadPoolExecutor)
        assert first._get_sdk_executor() is executor  # reused while alive
        assert second._get_sdk_executor() is not executor  # one pool per adapter/profile
    finally:
        first._shutdown_sdk_executor()
        second._shutdown_sdk_executor()


def test_sdk_executor_shutdown_is_final_and_idempotent():
    adapter = _adapter()
    executor = adapter._get_sdk_executor()
    adapter._shutdown_sdk_executor()
    assert getattr(executor, "_shutdown", False) is True
    assert adapter._sdk_executor is None
    adapter._shutdown_sdk_executor()  # idempotent
    with pytest.raises(RuntimeError):  # a real teardown is not resurrected
        adapter._get_sdk_executor()


@pytest.mark.asyncio
async def test_websocket_receive_loop_uses_owned_executor_not_default():
    adapter = _adapter()
    fake_loop = _FakeLoop()
    adapter._loop = fake_loop

    async def _noop():
        return None

    adapter._hydrate_bot_identity = _noop
    adapter._prepare_client = MagicMock(return_value="https://open.feishu.cn")
    with patch.object(feishu, "FEISHU_WEBSOCKET_AVAILABLE", True), \
         patch.object(feishu, "FeishuWSClient", MagicMock()), \
         patch.object(feishu, "lark", SimpleNamespace(LogLevel=SimpleNamespace(INFO=20))):
        await adapter._connect_websocket()
    try:
        assert fake_loop.captured_executor is not None
        assert fake_loop.captured_executor is adapter._sdk_executor
        assert isinstance(fake_loop.captured_executor, concurrent.futures.ThreadPoolExecutor)
    finally:
        adapter._shutdown_sdk_executor()


@pytest.mark.asyncio
async def test_disconnect_shuts_down_sdk_executor():
    adapter = _adapter()
    executor = adapter._get_sdk_executor()

    async def _noop(*_args, **_kwargs):
        return None

    adapter._teardown_ws_thread = _noop
    adapter._stop_webhook_server = _noop
    adapter._release_app_lock = _noop
    adapter._persist_seen_message_ids = lambda: None

    await adapter.disconnect()

    assert getattr(executor, "_shutdown", False) is True
    assert adapter._sdk_executor is None
