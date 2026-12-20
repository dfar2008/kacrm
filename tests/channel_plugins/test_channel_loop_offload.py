"""Blocking channel-plugin work executes outside the shared event-loop thread.

Moved from ``hermes/tests/gateway/test_multiplex_loop_offload.py`` (B3, B4) when
WeCom and Feishu left Hermes core (v1.0). Under multiplex every profile shares
one event loop, so inline disk/CPU work in an adapter stalls every tenant.
WeCom's offloads are carried by ``hermes-plugin-patches/wecom``; Feishu's image
read is upstream behavior.
"""
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


def _wecom():
    from gateway.config import PlatformConfig
    from kacrm_channel_plugins.wecom.adapter import WeComAdapter
    return WeComAdapter(PlatformConfig(enabled=True, extra={"bot_id": "b", "secret": "s"}))


class TestB3WecomMediaOffload:
    @pytest.mark.asyncio
    async def test_load_outbound_media_does_not_block_loop(self, tmp_path, monkeypatch):
        media = tmp_path / "pic.png"
        media.write_bytes(b"seed")
        loop_thread, reads = threading.get_ident(), []
        real_read = Path.read_bytes

        def read(path):
            reads.append(threading.get_ident())
            return real_read(path)

        monkeypatch.setattr(Path, "read_bytes", read)
        data, _ctype, name = await _wecom()._load_outbound_media(str(media))
        assert data == b"seed"
        assert name == "pic.png"
        assert reads and all(thread != loop_thread for thread in reads)

    @pytest.mark.asyncio
    async def test_upload_media_md5_is_offloaded(self, monkeypatch):
        from kacrm_channel_plugins.wecom import media
        adapter = _wecom()
        loop_thread, hashes, requests = threading.get_ident(), [], []
        md5 = media.hashlib.md5
        payload = b"media payload"
        expected = md5(payload).hexdigest()

        def hash_payload(data):
            hashes.append(threading.get_ident())
            return md5(data)

        async def request(command, body, label):
            requests.append(body)
            if label == "media upload init":
                return {"body": {"upload_id": "upload"}}
            if label == "media upload finish":
                return {"body": {"media_id": "media", "type": "image"}}
            return {"body": {}}

        monkeypatch.setattr(media.hashlib, "md5", hash_payload)
        monkeypatch.setattr(adapter, "_checked_request", request)
        result = await adapter._upload_media_bytes(payload, "image", "pic.png")
        assert requests[0]["md5"] == expected
        assert result["media_id"] == "media"
        assert hashes and all(thread != loop_thread for thread in hashes)


class TestB4FeishuImageReadOffload:
    @pytest.mark.asyncio
    async def test_image_read_offloaded(self, tmp_path, monkeypatch):
        from gateway.config import PlatformConfig
        from kacrm_channel_plugins.feishu.adapter import FeishuAdapter
        adapter = FeishuAdapter(PlatformConfig())
        image = tmp_path / "pic.png"
        image.write_bytes(b"image bytes")
        loop_thread, reads, uploads = threading.get_ident(), [], []
        real_read = Path.read_bytes

        def read(path):
            reads.append(threading.get_ident())
            return real_read(path)

        def upload(body):
            uploads.append(body["image"].getvalue())
            return {"image_key": "key"}

        adapter._client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(image=SimpleNamespace(create=upload))))
        monkeypatch.setattr(Path, "read_bytes", read)
        monkeypatch.setattr(adapter, "_build_image_upload_body", lambda **kwargs: kwargs)
        monkeypatch.setattr(adapter, "_build_image_upload_request", lambda body: body)
        monkeypatch.setattr(adapter, "_extract_response_field", lambda response, key: response[key])
        send = AsyncMock(return_value=SimpleNamespace(success=True))
        monkeypatch.setattr(adapter, "_send_uploaded_key", send)
        monkeypatch.setattr(adapter, "_finalize_send_result", lambda response, error: response)
        try:
            result = await adapter.send_image_file("chat", str(image))
            assert result.success
            assert uploads == [b"image bytes"]
            assert reads and all(thread != loop_thread for thread in reads)
            assert send.call_args.kwargs["key_payload"] == {"image_key": "key"}
        finally:
            adapter._shutdown_sdk_executor()
