"""Reading the agent's SSE frames as the cloud proxies them to the SPA.

The chat-completions stream carries more than ``chat.completion.chunk`` frames:
named events such as ``approval.request``, ``hermes.tool.progress`` and
``hermes.turn.done`` share the ``data:`` lines. ``approval.request`` even has a
``choices`` field, a list of strings (``once``, ``session``, ``always``,
``deny``), so code that assumes every frame is a completion chunk breaks on it.
"""
from __future__ import annotations

from typing import Any, Optional


def assistant_delta(frame: Any) -> Optional[dict]:
    """The ``choices[0].delta`` of a ``chat.completion.chunk`` frame, or None for any other payload."""
    if not isinstance(frame, dict):
        return None
    choices = frame.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    first = choices[0]
    if not isinstance(first, dict):
        return None
    delta = first.get("delta")
    return delta if isinstance(delta, dict) else None
