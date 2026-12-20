"""Multiplex identity resolution for the Feishu comment-rules store.

Moved from ``hermes/tests/gateway/test_multiplex_identity_resolution.py`` when
Feishu left Hermes core (v1.0). In KaCRM's single-process multiplexer, the
rules/pairing paths and their mtime cache must follow the *current* profile's
HERMES_HOME at call time; a path frozen at import would leak one tenant's
pairings into another. Upstream's plugin now resolves these per call.
"""

import contextlib
import json
import os
from pathlib import Path

from hermes_constants import reset_hermes_home_override, set_hermes_home_override


@contextlib.contextmanager
def _scope(home: Path):
    token = set_hermes_home_override(str(home))
    try:
        yield
    finally:
        reset_hermes_home_override(token)


def _two_homes(tmp_path):
    a = tmp_path / "profile_a"
    b = tmp_path / "profile_b"
    a.mkdir()
    b.mkdir()
    return a, b


# ---------------------------------------------------------------------------
# feishu_comment_rules.py
#    (paths AND the mtime-cache key must follow the current profile)
# ---------------------------------------------------------------------------

def test_feishu_comment_rules_paths_resolve_per_scope(tmp_path):
    from kacrm_channel_plugins.feishu import feishu_comment_rules as m

    a, b = _two_homes(tmp_path)
    with _scope(a):
        assert m._rules_file() == a / "feishu_comment_rules.json"
        assert m._pairing_file() == a / "feishu_comment_pairing.json"
    with _scope(b):
        assert m._rules_file() == b / "feishu_comment_rules.json"
        assert m._pairing_file() == b / "feishu_comment_pairing.json"


def test_feishu_comment_rules_cache_keyed_per_scope(tmp_path):
    """The mtime cache must be per-profile-path, not a single frozen-path cache."""
    from kacrm_channel_plugins.feishu import feishu_comment_rules as m

    a, b = _two_homes(tmp_path)
    # Native _MtimeCache shares an object, but keys its entries by the live
    # resolved path. Equal mtimes must still yield separate tenant data.
    for home, peer in ((a, "ou_a"), (b, "ou_b")):
        path = home / "feishu_comment_pairing.json"
        path.write_text(json.dumps({"approved": {peer: {"name": peer}}}))
        os.utime(path, (1700000000, 1700000000))
    with _scope(a):
        assert m.pairing_list() == {"ou_a": {"name": "ou_a"}}
    with _scope(b):
        assert m.pairing_list() == {"ou_b": {"name": "ou_b"}}
        m.pairing_add("ou_new")
    with _scope(a):
        assert m.pairing_list() == {"ou_a": {"name": "ou_a"}}
    with _scope(b):
        assert set(m.pairing_list()) == {"ou_b", "ou_new"}
