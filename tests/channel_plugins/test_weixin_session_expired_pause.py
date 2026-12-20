"""An expired Weixin login must not turn into a reconnect storm.

The plugin used to report a *retryable* fatal error on an expired session. The
gateway reconnects a retryable fatal adapter with no delay; the reconnect
succeeds (``connect()`` does not check the session) and the first poll expires
again. On production that looped about 380 times a minute for one profile.

KaCRM's patch restores the pre-plugin core behaviour: pause the poll loop and
poll again later, without a fatal error. Re-scanning the QR code rebuilds the
adapter; the cloud's channel probe reports the expired login meanwhile.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig
import kacrm_channel_plugins.weixin.adapter as wx


@pytest.mark.asyncio
async def test_expired_session_pauses_and_polls_again_without_a_fatal_error(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    adapter = wx.WeixinAdapter(PlatformConfig(enabled=True, extra={"token": "tok"}))
    polls = []

    async def get_updates(*args, **kwargs):
        polls.append(1)
        if len(polls) >= 3:
            adapter._running = False  # end the loop after the second pause
        return {"ret": wx.SESSION_EXPIRED_ERRCODE, "errmsg": "session expired"}

    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(wx, "_get_updates", get_updates)
    monkeypatch.setattr(wx.asyncio, "sleep", fake_sleep)
    adapter._running = True
    adapter._poll_session = object()
    fatal_calls = []
    adapter.set_fatal_error_handler(lambda a: fatal_calls.append(a.fatal_error_code))

    await asyncio.wait_for(adapter._poll_loop(), timeout=5)

    assert len(polls) == 3, "the loop must keep polling after an expired session"
    assert sleeps[:2] == [wx.SESSION_EXPIRED_PAUSE_SECONDS] * 2
    assert wx.SESSION_EXPIRED_PAUSE_SECONDS >= 300, "a short pause would still hammer iLink"
    assert adapter.has_fatal_error is False
    assert fatal_calls == []
