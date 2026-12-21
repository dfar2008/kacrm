"""hermes_plugin_sync: vendored channel plugins land in a home, patched, idempotently."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from hermes_cloud.app import hermes_plugin_sync as sync


def _fake_plugin(tmp_path: Path, name: str = "demo") -> sync.PinnedPlugin:
    vendored = tmp_path / "hermes-plugins" / name
    vendored.mkdir(parents=True)
    (vendored / "adapter.py").write_text("GREETING = 'hello'\n", encoding="utf-8")
    (vendored / "__pycache__").mkdir()
    (vendored / "__pycache__" / "x.pyc").write_bytes(b"\0")
    return sync.PinnedPlugin(name=name, repo="r", commit="c" * 40, tree="t" * 40)


@pytest.fixture
def layout(tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "PLUGINS_DIR", tmp_path / "hermes-plugins")
    monkeypatch.setattr(sync, "PATCHES_DIR", tmp_path / "hermes-plugin-patches")
    return tmp_path


def _write_patch(layout: Path, name: str, filename: str, old: str, new: str) -> Path:
    patch_dir = layout / "hermes-plugin-patches" / name
    patch_dir.mkdir(parents=True, exist_ok=True)
    patch = patch_dir / filename
    patch.write_text(
        "diff --git a/adapter.py b/adapter.py\n"
        "--- a/adapter.py\n+++ b/adapter.py\n"
        f"@@ -1 +1 @@\n-{old}\n+{new}\n",
        encoding="utf-8",
    )
    return patch


def test_install_copies_pristine_and_skips_bytecode(layout):
    plugin = _fake_plugin(layout)
    home = layout / "home"
    assert sync.sync_channel_plugins(home, [plugin]) == ["demo"]
    installed = home / "plugins" / "demo"
    assert (installed / "adapter.py").read_text() == "GREETING = 'hello'\n"
    assert not (installed / "__pycache__").exists()
    assert (installed / sync.STAMP_NAME).read_text().strip() == plugin.stamp()


def test_second_sync_is_a_no_op(layout):
    plugin = _fake_plugin(layout)
    home = layout / "home"
    sync.sync_channel_plugins(home, [plugin])
    assert sync.sync_channel_plugins(home, [plugin]) == []


def test_patches_apply_and_a_new_patch_reinstalls(layout):
    plugin = _fake_plugin(layout)
    home = layout / "home"
    _write_patch(layout, "demo", "10-a.patch", "GREETING = 'hello'", "GREETING = 'kacrm'")
    sync.sync_channel_plugins(home, [plugin])
    assert (home / "plugins" / "demo" / "adapter.py").read_text() == "GREETING = 'kacrm'\n"
    # Repository copy stays pristine.
    assert (layout / "hermes-plugins" / "demo" / "adapter.py").read_text() == "GREETING = 'hello'\n"

    _write_patch(layout, "demo", "20-b.patch", "GREETING = 'kacrm'", "GREETING = 'KaCRM'")
    assert sync.sync_channel_plugins(home, [plugin]) == ["demo"]
    assert (home / "plugins" / "demo" / "adapter.py").read_text() == "GREETING = 'KaCRM'\n"


def test_failed_patch_keeps_previous_install(layout):
    plugin = _fake_plugin(layout)
    home = layout / "home"
    sync.sync_channel_plugins(home, [plugin])
    _write_patch(layout, "demo", "10-bad.patch", "NOT THERE", "x")
    with pytest.raises(sync.PluginSyncError):
        sync.sync_channel_plugins(home, [plugin])
    assert (home / "plugins" / "demo" / "adapter.py").read_text() == "GREETING = 'hello'\n"
    assert [p.name for p in (home / "plugins").iterdir()] == ["demo"]


def test_seed_plugin_config_enables_and_respects_disabled():
    plugins = [sync.PinnedPlugin(n, "r", "c", "t") for n in ("feishu", "weixin")]
    config = {"plugins": {"enabled": ["kanban"], "disabled": ["weixin"]}, "security": {"x": 1}}
    out = sync.seed_plugin_config(config, plugins)
    assert out["plugins"]["enabled"] == ["kanban", "feishu"]
    assert out["_left_core_installed"] == ["feishu", "weixin"]
    assert out["security"] == {"x": 1, "allow_lazy_installs": False}
    # Idempotent.
    assert sync.seed_plugin_config(out, plugins)["plugins"]["enabled"] == ["kanban", "feishu"]


def test_vendored_pins_match_tree_hashes():
    """Each vendored plugin hashes to the tree its PINS line records (the copy is unmodified)."""
    repo = sync.REPO_ROOT
    for plugin in sync.pinned_plugins():
        result = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", f"HEAD:hermes-plugins/{plugin.name}"],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            pytest.skip("vendored plugins not committed yet")
        assert result.stdout.strip() == plugin.tree, plugin.name


def test_plugin_patches_apply_to_the_deployed_tree_without_tests(tmp_path):
    """scripts/deploy-to-server.sh ships hermes-plugins/ without each plugin's tests/ directory.
    A patch that touches tests/ fails to apply there, the install is only logged, and every profile
    keeps running the previous plugin (this happened with a Weixin fix). Patches stay runtime-only."""
    import shutil
    import subprocess

    from hermes_cloud.app.hermes_plugin_sync import pinned_plugins

    for plugin in pinned_plugins():
        work = tmp_path / plugin.name
        shutil.copytree(plugin.source_dir, work, ignore=shutil.ignore_patterns("tests", "__pycache__"))
        for patch in plugin.patches():
            result = subprocess.run(["git", "apply", "--check", "--whitespace=nowarn", str(patch)],
                                    cwd=work, capture_output=True, text=True)
            assert result.returncode == 0, f"{plugin.name}/{patch.name}: {result.stderr.strip()}"


def test_stale_installs_reports_homes_running_an_older_plugin(tmp_path):
    from hermes_cloud.app.hermes_plugin_sync import STAMP_NAME, install_plugin, pinned_plugins, stale_installs

    plugin = next(p for p in pinned_plugins() if p.name == "weixin")
    fresh, old = tmp_path / "fresh", tmp_path / "old"
    install_plugin(plugin, fresh)
    install_plugin(plugin, old)
    (old / "plugins" / "weixin" / STAMP_NAME).write_text("an-older-stamp", encoding="utf-8")
    assert stale_installs([fresh, old, tmp_path / "no-channels"], [plugin]) == [str(old / "plugins" / "weixin")]
