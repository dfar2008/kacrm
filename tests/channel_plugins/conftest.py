"""conftest for KaCRM channel-plugin tests.

Hermes v1.0 moved the Feishu, Weixin, DingTalk and WeCom adapters out of core.
KaCRM vendors them under ``hermes-plugins/`` and patches them with
``hermes-plugin-patches/``; these tests exercise the *patched* copy, imported
as ``kacrm_channel_plugins.<name>.<submodule>`` via ``import_plugin_module``.

Run with ``PYTHONPATH=hermes:.`` so Hermes core (``gateway``, ``hermes_constants``)
is importable.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

# Isolate Hermes from the developer's real ~/.hermes before anything imports
# ``hermes_constants`` (plugin modules resolve some paths at import time).
_HERMES_HOME = Path(tempfile.mkdtemp(prefix="kacrm-channel-plugins-home-"))
os.environ["HERMES_HOME"] = str(_HERMES_HOME)

import pytest  # noqa: E402

from hermes_cloud.app.hermes_plugin_sync import import_plugin_module  # noqa: E402

PLUGIN_HOME = Path(tempfile.mkdtemp(prefix="kacrm-channel-plugins-"))
CHANNEL_PLUGINS = ("feishu", "weixin", "dingtalk", "wecom")

# Install + import each patched plugin once so test modules can import
# ``kacrm_channel_plugins.<name>.*`` at module level.
for _name in CHANNEL_PLUGINS:
    import_plugin_module(_name, "adapter", PLUGIN_HOME)


@pytest.fixture(autouse=True)
def _plugin_platforms(monkeypatch):
    """Resolve ``Platform("feishu")`` etc. as a KaCRM profile would.

    ``Platform(<name>)`` resolves only once the plugin registers its platform;
    pretend they are registered and drop the cached enum members afterwards.
    """
    from gateway.config import Platform
    from gateway.platform_registry import platform_registry

    real = platform_registry.is_registered
    monkeypatch.setattr(platform_registry, "is_registered",
                        lambda name: name in CHANNEL_PLUGINS or real(name))
    preexisting = {v for v in CHANNEL_PLUGINS if v in Platform._value2member_map_}
    yield
    for value in CHANNEL_PLUGINS:
        if value in preexisting:
            continue
        member = Platform._value2member_map_.pop(value, None)
        if member is not None:
            Platform._member_map_.pop(member._name_, None)
