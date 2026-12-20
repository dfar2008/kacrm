"""Non-blocking iLink QR primitives for Weixin/WeChat onboarding."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from kacrm_channel_plugins.weixin.adapter import qr_poll_once_async, qr_start_async


@pytest.mark.asyncio
async def test_qr_start_returns_qrcode_and_url():
    """SPA needs both the hex qrcode (for subsequent polls) and the
    qrcode_url (the scannable liteapp URL to render as a QR image)."""
    mock_resp = {
        "qrcode": "abc123def456",
        "qrcode_img_content": "https://wxapi.weixin.qq.com/ilink/qr/abc123def456",
    }
    with patch("kacrm_channel_plugins.weixin.adapter._api_get",
               new_callable=AsyncMock) as mock_get:
        mock_get.return_value = mock_resp
        result = await qr_start_async()
    assert result["qrcode"] == "abc123def456"
    assert result["qrcode_url"].startswith("https://wxapi.weixin.qq.com")
    assert "base_url" in result
    assert "expire_in" in result


@pytest.mark.asyncio
async def test_qr_start_raises_when_qrcode_missing():
    """If iLink returns the wrong shape, error early so the SPA shows
    a clear failure rather than silently producing a non-scannable
    QR."""
    with patch("kacrm_channel_plugins.weixin.adapter._api_get",
               new_callable=AsyncMock) as mock_get:
        mock_get.return_value = {"qrcode_img_content": "https://x.y"}
        with pytest.raises(RuntimeError, match="qrcode"):
            await qr_start_async()


@pytest.mark.asyncio
async def test_qr_start_wraps_transport_errors():
    with patch("kacrm_channel_plugins.weixin.adapter._api_get",
               new_callable=AsyncMock) as mock_get:
        mock_get.side_effect = ConnectionError("network down")
        with pytest.raises(RuntimeError, match="iLink QR fetch failed"):
            await qr_start_async()


# ---------------------------------------------------------------------------
# qr_poll_once_async
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_poll_wait_returns_pending():
    with patch("kacrm_channel_plugins.weixin.adapter._api_get",
               new_callable=AsyncMock) as mock_get:
        mock_get.return_value = {"status": "wait"}
        result = await qr_poll_once_async("abc")
    assert result["status"] == "pending"


@pytest.mark.asyncio
async def test_poll_scaned_returns_scanned():
    """'scaned' = user scanned but hasn't tapped confirm yet — SPA
    shows '请在微信里确认...' state."""
    with patch("kacrm_channel_plugins.weixin.adapter._api_get",
               new_callable=AsyncMock) as mock_get:
        mock_get.return_value = {"status": "scaned"}
        result = await qr_poll_once_async("abc")
    assert result["status"] == "scanned"


@pytest.mark.asyncio
async def test_poll_redirect_returns_new_base_url():
    """iLink load-balances by handing the client a new host mid-scan;
    subsequent polls must hit the new host."""
    with patch("kacrm_channel_plugins.weixin.adapter._api_get",
               new_callable=AsyncMock) as mock_get:
        mock_get.return_value = {
            "status": "scaned_but_redirect",
            "redirect_host": "ilinkai-shenzhen.weixin.qq.com",
        }
        result = await qr_poll_once_async("abc")
    assert result["status"] == "redirect"
    assert result["base_url"] == "https://ilinkai-shenzhen.weixin.qq.com"


@pytest.mark.asyncio
async def test_poll_redirect_without_host_returns_pending():
    """Malformed redirect (no redirect_host) is a transient anomaly —
    behave like 'pending' rather than crashing."""
    with patch("kacrm_channel_plugins.weixin.adapter._api_get",
               new_callable=AsyncMock) as mock_get:
        mock_get.return_value = {"status": "scaned_but_redirect"}
        result = await qr_poll_once_async("abc")
    assert result["status"] == "pending"


@pytest.mark.asyncio
async def test_poll_expired_returns_expired():
    with patch("kacrm_channel_plugins.weixin.adapter._api_get",
               new_callable=AsyncMock) as mock_get:
        mock_get.return_value = {"status": "expired"}
        result = await qr_poll_once_async("abc")
    assert result["status"] == "expired"


@pytest.mark.asyncio
async def test_poll_confirmed_returns_creds():
    with patch("kacrm_channel_plugins.weixin.adapter._api_get",
               new_callable=AsyncMock) as mock_get:
        mock_get.return_value = {
            "status": "confirmed",
            "ilink_bot_id": "abc123@im.bot",
            "bot_token": "secret-bot-token",
            "baseurl": "https://ilinkai-bj.weixin.qq.com",
            "ilink_user_id": "u_zhang_san",
        }
        result = await qr_poll_once_async("abc", hermes_home=None)
    assert result["status"] == "completed"
    assert result["creds"]["account_id"] == "abc123@im.bot"
    assert result["creds"]["token"] == "secret-bot-token"
    assert result["creds"]["base_url"] == "https://ilinkai-bj.weixin.qq.com"
    assert result["creds"]["user_id"] == "u_zhang_san"


@pytest.mark.asyncio
async def test_poll_confirmed_incomplete_payload_returns_error():
    """If iLink reports confirmed but the credential fields are
    missing, surface as error — don't proceed with empty creds."""
    with patch("kacrm_channel_plugins.weixin.adapter._api_get",
               new_callable=AsyncMock) as mock_get:
        mock_get.return_value = {"status": "confirmed", "ilink_bot_id": "abc"}
        result = await qr_poll_once_async("abc")
    assert result["status"] == "error"
    assert "incomplete" in result["message"]


@pytest.mark.asyncio
async def test_poll_handles_transport_failure():
    with patch("kacrm_channel_plugins.weixin.adapter._api_get",
               new_callable=AsyncMock) as mock_get:
        mock_get.side_effect = ConnectionError("net down")
        result = await qr_poll_once_async("abc")
    assert result["status"] == "error"
    assert "transport" in result["message"]


@pytest.mark.asyncio
async def test_poll_unknown_status_returns_error():
    """Future iLink statuses we don't recognize surface as an error
    so the SPA doesn't silently loop forever on an unknown state."""
    with patch("kacrm_channel_plugins.weixin.adapter._api_get",
               new_callable=AsyncMock) as mock_get:
        mock_get.return_value = {"status": "deprecated_status_x"}
        result = await qr_poll_once_async("abc")
    assert result["status"] == "error"


@pytest.mark.asyncio
async def test_poll_confirmed_persists_to_hermes_home_when_provided(tmp_path):
    """If caller passes hermes_home, persist creds via
    save_weixin_account so the next process boot finds them."""
    with patch("kacrm_channel_plugins.weixin.adapter._api_get",
               new_callable=AsyncMock) as mock_get, \
         patch("kacrm_channel_plugins.weixin.adapter.save_weixin_account") as mock_save:
        mock_get.return_value = {
            "status": "confirmed",
            "ilink_bot_id": "abc@im.bot",
            "bot_token": "t",
            "baseurl": "https://x.y",
            "ilink_user_id": "u",
        }
        await qr_poll_once_async("abc", hermes_home=str(tmp_path))
    mock_save.assert_called_once()
    kwargs = mock_save.call_args.kwargs
    assert kwargs["account_id"] == "abc@im.bot"
    assert kwargs["token"] == "t"
