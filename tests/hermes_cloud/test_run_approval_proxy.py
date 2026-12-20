"""Web-chat command approvals (Hermes v1.0 streaming chat completions).

The gateway streams ``event: approval.request`` and waits for
``POST /v1/runs/{run_id}/approval``. Two cloud pieces make that work from the SPA:

* the streaming proxy keeps forwarding when a frame is not a completion chunk
  (``approval.request`` has a ``choices`` list of strings; reading it as a
  chunk raised and cut the stream, and the gateway then stopped the turn and
  withdrew the approval), and
* ``POST /v1/runs/{run_id}/approval`` forwards the answer to the caller's own
  profile gateway.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient

from hermes_cloud.app.config import AppConfig
from hermes_cloud.app.main import create_app
from hermes_cloud.app.sse_frames import assistant_delta

APPROVAL_FRAME = {
    "object": "hermes.run.event", "event": "approval.request", "run_id": "chatcmpl-abc123",
    "request_id": "req-1", "execution_generation": 1, "command": "python3 -c \"print(1)\"", "description": "script execution",
    "choices": ["once", "session", "always", "deny"],
}


def test_assistant_delta_reads_completion_chunks():
    chunk = {"object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"content": "hi"}}]}
    assert assistant_delta(chunk) == {"content": "hi"}


@pytest.mark.parametrize("frame", [
    APPROVAL_FRAME,                                   # choices: list of strings
    {"tool": "terminal", "status": "running"},        # hermes.tool.progress
    {"total_ms": 10, "api_calls": 1},                 # hermes.turn.done
    {"choices": []}, {"choices": [None]}, {"choices": [{"delta": "x"}]},
    ["not", "a", "dict"], "text", None,
])
def test_assistant_delta_ignores_every_other_frame(frame):
    assert assistant_delta(frame) is None


@dataclass
class _User:
    id: str
    is_admin: bool = False


@dataclass
class _Profile:
    id: str
    user_id: str
    is_active: bool = True


class _AuthStore:
    def authenticate_user(self, token):
        return token if token == "user-a" else None

    def get_user(self, uid):
        return _User(id=uid) if uid == "user-a" else None


class _ProfileStore:
    def get_profile(self, pid):
        return _Profile(id="p-a", user_id="user-a") if pid == "p-a" else None

    def ensure_default_profile(self, *, user_id):
        return _Profile(id="p-a", user_id=user_id)


@pytest.fixture
def setup(tmp_path: Path, monkeypatch):
    app = create_app(AppConfig(internal_key="k", hermes_home_root=str(tmp_path), api_keys={"user-a": "user-a"}))
    app.state.auth_store = _AuthStore()
    app.state.profile_store = _ProfileStore()
    pm = MagicMock()
    pm.ensure_running = AsyncMock(return_value=9100)
    pm.mux_path_prefix = MagicMock(return_value="/p/p-a")
    app.state.profile_manager = pm
    calls = []

    async def fake_request(method, url, headers=None, content=None, **kwargs):
        calls.append({"method": method, "url": url, "content": content})
        return httpx.Response(200, headers={"content-type": "application/json"},
                              content=b'{"object":"hermes.run.approval_response","resolved":1}')

    app.state.http_client = MagicMock()
    app.state.http_client.request = fake_request
    return TestClient(app), calls


def test_approval_answer_is_forwarded_to_the_callers_gateway(setup):
    client, calls = setup
    body = {"choice": "once", "request_id": "req-1", "execution_generation": 1}
    resp = client.post("/v1/runs/chatcmpl-abc123/approval", json=body,
                       headers={"Authorization": "Bearer user-a", "X-Profile-Id": "p-a"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["resolved"] == 1
    assert len(calls) == 1
    assert calls[0]["method"] == "POST"
    assert calls[0]["url"] == "http://127.0.0.1:9100/p/p-a/v1/runs/chatcmpl-abc123/approval"
    assert json.loads(calls[0]["content"]) == body


def test_approval_rejects_a_malformed_run_id(setup):
    client, calls = setup
    resp = client.post("/v1/runs/bad%2F..%2Fid/approval", json={"choice": "once"},
                       headers={"Authorization": "Bearer user-a"})
    assert resp.status_code in (400, 404)
    assert calls == []


def test_approval_requires_authentication(setup):
    client, calls = setup
    resp = client.post("/v1/runs/chatcmpl-abc123/approval", json={"choice": "once"})
    assert resp.status_code == 401
    assert calls == []


def test_stream_proxy_forwards_past_an_approval_request(setup, monkeypatch):
    """The regression: the proxy read approval.request as a completion chunk, raised, and cut the stream."""
    client, _ = setup
    app = client.app
    frames = [
        b'data: {"object":"chat.completion.chunk","choices":[{"index":0,"delta":{"role":"assistant"}}]}\n\n',
        b'event: approval.request\ndata: ' + json.dumps(APPROVAL_FRAME).encode() + b'\n\n',
        b': keepalive\n\n',
        b'data: {"object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"after approval"}}]}\n\n',
        b'data: [DONE]\n\n',
    ]

    class _Upstream:
        status_code = 200
        headers = {"content-type": "text/event-stream", "X-Hermes-Session-Id": "web-1"}

        async def aiter_bytes(self):
            for frame in frames:
                yield frame

    class _StreamCM:
        async def __aenter__(self):
            return _Upstream()

        async def __aexit__(self, *exc):
            return False

    app.state.http_client.stream = MagicMock(return_value=_StreamCM())
    resp = client.post("/v1/chat/completions",
                       json={"stream": True, "messages": [{"role": "user", "content": "run it"}]},
                       headers={"Authorization": "Bearer user-a", "X-Profile-Id": "p-a"})
    assert resp.status_code == 200, resp.text
    body = resp.content
    assert b"event: approval.request" in body
    assert b"after approval" in body
    assert b"[DONE]" in body
