"""The CRM tools must reach the agent through Hermes' real tool discovery.

Hermes v1.0 replaced the scan of ``tools/`` with a fixed module list
(``tools.registry._TOOL_MODULES``). The v1.0.4 upgrade shipped without
``tools.crm_tools`` in that list: every acceptance test imported the module
directly, so they passed while production agents had no CRM tools at all and
fell back to raw SQL through the terminal.

These tests run discovery the way a gateway does, in a fresh interpreter (no
stubbed packages, no module already imported), and check the CRM toolset is
registered and offered as a toolset.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

_PROBE = """
import json, logging, io
_log = io.StringIO()
_h = logging.StreamHandler(_log); _h.setLevel(logging.INFO)
logging.getLogger("tools.crm_tools").addHandler(_h); logging.getLogger("tools.crm_tools").setLevel(logging.INFO)
from tools.registry import discover_builtin_tools, registry, _TOOL_MODULES
imported = discover_builtin_tools()
from tools.toolsets import _get_plugin_toolset_keys
names = sorted(n for n in registry.get_all_tool_names() if registry.get_toolset_for_tool(n) == "crm")
print(json.dumps({"listed": "tools.crm_tools" in _TOOL_MODULES,
                  "imported": "tools.crm_tools" in imported,
                  "crm_tools": names,
                  "crm_toolset_offered": "crm" in _get_plugin_toolset_keys(),
                  "log": _log.getvalue()[-1500:]}))
"""


def _probe(**env_overrides: str) -> dict:
    env = {k: v for k, v in os.environ.items()
           if k not in ("HERMES_CLOUD_INTERNAL_KEY", "CRM_USER_ID")}
    env.update(PYTHONPATH=f"{REPO / 'hermes'}{os.pathsep}{REPO}",
               HERMES_HOME=tempfile.mkdtemp(prefix="kacrm-tool-discovery-"), **env_overrides)
    out = subprocess.run([sys.executable, "-c", _PROBE], cwd=REPO, env=env, capture_output=True,
                         text=True, timeout=180)
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_cloud_gateway_discovers_the_crm_tools():
    """A gateway the cloud spawned (HERMES_CLOUD_INTERNAL_KEY) gets the real CRM tools from discovery,
    even though multiplexing is not on yet when the tool modules are imported."""
    result = _probe(HERMES_CLOUD_INTERNAL_KEY="test-key")
    assert result["listed"], "tools.crm_tools is missing from tools.registry._TOOL_MODULES"
    assert result["imported"]
    for tool in ("crm_search", "crm_get", "crm_write", "crm_note_create"):
        assert tool in result["crm_tools"], (
            f"{tool} not registered by discovery: {result['crm_tools']}; crm_tools log: {result['log']}")
    assert result["crm_toolset_offered"], "the crm toolset is not offered to platforms"


def test_standalone_hermes_registers_only_the_sentinel():
    """Without the cloud (no CRM_USER_ID, no multiplexing, no internal key) Hermes stays usable on its
    own: only the load marker registers."""
    result = _probe()
    assert result["imported"]
    assert result["crm_tools"] == ["_crm_tools_loaded_marker"], result["crm_tools"]
