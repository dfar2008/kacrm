"""Non-blocking QR primitives for Feishu/Lark device-code registration.

``qr_register()`` blocks in a poll loop, which doesn't fit an HTTP
request-response context. ``qr_start()`` + ``qr_poll_once()`` let
cloud's SPA endpoints drive the loop themselves.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from kacrm_channel_plugins.feishu.adapter import qr_poll_once, qr_start


# ---------------------------------------------------------------------------
# qr_start
# ---------------------------------------------------------------------------


def test_qr_start_returns_device_code_and_qr_url():
    """The start call must return everything the SPA needs to render
    the QR code: device_code (opaque), qr_url (to display), interval
    (suggested poll cadence), expire_in (countdown)."""
    init_mock = {"supported_auth_methods": ["client_secret"]}
    begin_mock = {
        "device_code": "dc_xyz",
        "user_code": "ABCD-EFGH",
        # Feishu's API returns the QR URL under ``verification_uri_complete``;
        # _begin_registration reads from that key and appends from/tp params.
        "verification_uri_complete": "https://applink.feishu.cn/client/passport/code_login?action=dc_xyz",
        "interval": 5,
        "expire_in": 600,
    }
    with patch("kacrm_channel_plugins.feishu.adapter._post_registration") as mock_post:
        mock_post.side_effect = [init_mock, begin_mock]
        result = qr_start(domain="feishu")
    assert result["device_code"] == "dc_xyz"
    assert result["user_code"] == "ABCD-EFGH"
    assert "applink.feishu.cn" in result["qr_url"]
    assert result["interval"] == 5
    assert result["expire_in"] == 600
    assert result["domain"] == "feishu"


def test_qr_start_supports_lark_domain():
    """Passing domain='lark' should hit Lark's registration endpoint
    (different base URL) — verifies we don't hardcode 'feishu'."""
    with patch("kacrm_channel_plugins.feishu.adapter._post_registration") as mock_post:
        mock_post.side_effect = [
            {"supported_auth_methods": ["client_secret"]},
            {"device_code": "x", "user_code": "u",
             "verification_uri_complete": "https://lark.x/y",
             "interval": 5, "expire_in": 600},
        ]
        result = qr_start(domain="lark")
    assert result["domain"] == "lark"


def test_qr_start_raises_on_unsupported_auth():
    """If Feishu's environment doesn't support client_secret auth
    (rare misconfiguration), the start call raises with a clear
    message rather than silently producing a broken device_code."""
    with patch("kacrm_channel_plugins.feishu.adapter._post_registration") as mock_post:
        mock_post.return_value = {"supported_auth_methods": ["password"]}
        with pytest.raises(RuntimeError, match="client_secret"):
            qr_start(domain="feishu")


def test_qr_start_uses_default_interval_when_server_omits():
    with patch("kacrm_channel_plugins.feishu.adapter._post_registration") as mock_post:
        mock_post.side_effect = [
            {"supported_auth_methods": ["client_secret"]},
            {"device_code": "x", "user_code": "u",
             "verification_uri_complete": "https://x.y"},
        ]
        result = qr_start()
    assert result["interval"] == 5  # default fallback
    assert result["expire_in"] == 600


# ---------------------------------------------------------------------------
# qr_poll_once
# ---------------------------------------------------------------------------


def test_qr_poll_pending_returns_pending():
    """authorization_pending is the expected state while the user is
    still scanning — caller keeps polling."""
    with patch("kacrm_channel_plugins.feishu.adapter._post_registration") as mock_post:
        mock_post.return_value = {"error": "authorization_pending"}
        result = qr_poll_once("dc_xyz", domain="feishu")
    assert result["status"] == "pending"


def test_qr_poll_pending_propagates_detected_domain():
    """User's tenant brand is reported mid-flow — caller switches
    base URL on next poll if Lark was detected."""
    with patch("kacrm_channel_plugins.feishu.adapter._post_registration") as mock_post:
        mock_post.return_value = {
            "error": "authorization_pending",
            "user_info": {"tenant_brand": "lark"},
        }
        result = qr_poll_once("dc_xyz", domain="feishu")
    assert result["status"] == "pending"
    assert result["domain"] == "lark"


def test_qr_poll_completed_returns_creds_with_bot_info():
    """When the user confirms, Feishu returns client_id/client_secret.
    qr_poll_once also probes /bot/v3/info best-effort to enrich with
    bot_name/bot_open_id for the SPA's "Connected — {bot_name}" pill."""
    poll_resp = {
        "client_id": "cli_provisioned",
        "client_secret": "secret_provisioned",
        "user_info": {"open_id": "ou_user_who_scanned", "tenant_brand": "feishu"},
    }
    with patch("kacrm_channel_plugins.feishu.adapter._post_registration") as mock_post, \
         patch("kacrm_channel_plugins.feishu.adapter.probe_bot") as mock_probe:
        mock_post.return_value = poll_resp
        mock_probe.return_value = {
            "bot_name": "hermes-personalagent-1",
            "bot_open_id": "ou_bot_xyz",
        }
        result = qr_poll_once("dc_xyz", domain="feishu")
    assert result["status"] == "completed"
    assert result["creds"]["app_id"] == "cli_provisioned"
    assert result["creds"]["app_secret"] == "secret_provisioned"
    assert result["creds"]["domain"] == "feishu"
    assert result["creds"]["bot_name"] == "hermes-personalagent-1"
    assert result["creds"]["bot_open_id"] == "ou_bot_xyz"


def test_qr_poll_completed_tolerates_bot_probe_failure():
    """probe_bot returning None must not crash the poll — bot_name
    falls back to None and the caller can re-probe later."""
    with patch("kacrm_channel_plugins.feishu.adapter._post_registration") as mock_post, \
         patch("kacrm_channel_plugins.feishu.adapter.probe_bot") as mock_probe:
        mock_post.return_value = {
            "client_id": "x", "client_secret": "y",
            "user_info": {"open_id": "ou"},
        }
        mock_probe.return_value = None
        result = qr_poll_once("dc", domain="feishu")
    assert result["status"] == "completed"
    assert result["creds"]["bot_name"] is None


def test_qr_poll_auto_switches_to_lark_when_tenant_brand_lark():
    """If start hit Feishu but the scanning user's tenant is Lark, the
    detected domain in the completed creds reflects that — so cloud
    saves the right domain into config.yaml."""
    with patch("kacrm_channel_plugins.feishu.adapter._post_registration") as mock_post, \
         patch("kacrm_channel_plugins.feishu.adapter.probe_bot") as mock_probe:
        mock_post.return_value = {
            "client_id": "x", "client_secret": "y",
            "user_info": {"tenant_brand": "lark", "open_id": "ou"},
        }
        mock_probe.return_value = None
        result = qr_poll_once("dc", domain="feishu")
    assert result["status"] == "completed"
    assert result["creds"]["domain"] == "lark"
    assert result["domain"] == "lark"


def test_qr_poll_denied_returns_denied():
    """User rejected on phone — distinct from expired so the SPA can
    show "您拒绝了授权" instead of "二维码过期"."""
    with patch("kacrm_channel_plugins.feishu.adapter._post_registration") as mock_post:
        mock_post.return_value = {"error": "access_denied"}
        result = qr_poll_once("dc", domain="feishu")
    assert result["status"] == "denied"


def test_qr_poll_expired_returns_expired():
    with patch("kacrm_channel_plugins.feishu.adapter._post_registration") as mock_post:
        mock_post.return_value = {"error": "expired_token"}
        result = qr_poll_once("dc", domain="feishu")
    assert result["status"] == "expired"


def test_qr_poll_unknown_error_returns_error():
    """Anything Feishu sends back that isn't pending/completed/denied/
    expired surfaces as a structured error (so logs preserve the raw
    message for debugging)."""
    with patch("kacrm_channel_plugins.feishu.adapter._post_registration") as mock_post:
        mock_post.return_value = {"error": "slow_down"}
        result = qr_poll_once("dc", domain="feishu")
    assert result["status"] == "error"
    assert "slow_down" in result["message"]


def test_qr_poll_handles_transport_failure():
    """Network failures during poll shouldn't kill the loop — return
    a structured error and let the caller retry."""
    from urllib.error import URLError
    with patch("kacrm_channel_plugins.feishu.adapter._post_registration") as mock_post:
        mock_post.side_effect = URLError("connection refused")
        result = qr_poll_once("dc", domain="feishu")
    assert result["status"] == "error"
    assert "transport" in result["message"]
