"""Install KaCRM's pinned Hermes channel plugins into a Hermes home.

Hermes v1.0 moved the Feishu, Weixin, DingTalk and WeCom platform adapters out
of core into catalog plugins. Hermes discovers a user plugin at
``$HERMES_HOME/plugins/<name>/`` and its left-core migration treats that
directory as "installed", so it never reaches for the network.

KaCRM vendors each plugin unmodified under ``hermes-plugins/<name>/`` at the
commit Hermes' own ``plugin-catalog`` pins (``hermes-plugins/PINS``), and keeps
its own changes as patches under ``hermes-plugin-patches/<name>/*.patch``.
:func:`sync_channel_plugins` copies the pristine tree into the home, applies
the patches, and writes a stamp (pinned tree + patch digests) so an unchanged
plugin is left alone on the next call. The repository copy is never modified.

:func:`seed_plugin_config` enables the plugins in a home's config and turns
off Hermes' lazy network installs.
"""
from __future__ import annotations

import hashlib
import logging
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGINS_DIR = REPO_ROOT / "hermes-plugins"
PATCHES_DIR = REPO_ROOT / "hermes-plugin-patches"
STAMP_NAME = ".kacrm-plugin-stamp"

# Hermes config keys the left-core migration reads (hermes_cli/left_core_migration/migrate.py).
_LEFT_CORE_INSTALLED_KEY = "_left_core_installed"


class PluginSyncError(RuntimeError):
    """A plugin could not be installed into a home."""


@dataclass(frozen=True)
class PinnedPlugin:
    name: str
    repo: str
    commit: str
    tree: str

    @property
    def source_dir(self) -> Path:
        return PLUGINS_DIR / self.name

    def patches(self) -> list[Path]:
        return sorted((PATCHES_DIR / self.name).glob("*.patch"))

    def stamp(self) -> str:
        digest = hashlib.sha256(f"{self.name}\0{self.commit}\0{self.tree}\0".encode())
        for patch in self.patches():
            digest.update(patch.name.encode() + b"\0" + patch.read_bytes() + b"\0")
        return digest.hexdigest()


def pinned_plugins(pins_file: Optional[Path] = None) -> list[PinnedPlugin]:
    """The plugins ``hermes-plugins/PINS`` lists (``name repo commit tree`` per line, ``#`` comments)."""
    path = pins_file or PLUGINS_DIR / "PINS"
    plugins: list[PinnedPlugin] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name, repo, commit, tree = line.split()
        plugins.append(PinnedPlugin(name=name, repo=repo, commit=commit, tree=tree))
    return plugins


def _read_stamp(target: Path) -> Optional[str]:
    try:
        return (target / STAMP_NAME).read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _apply_patches(work: Path, patches: Iterable[Path]) -> None:
    for patch in patches:
        # ``git apply`` outside a repository acts like ``patch -p1`` with git's strictness.
        result = subprocess.run(
            ["git", "apply", "--whitespace=nowarn", str(patch)],
            cwd=work, capture_output=True, text=True,
        )
        if result.returncode != 0:
            raise PluginSyncError(f"cannot apply {patch.parent.name}/{patch.name}: {result.stderr.strip()}")


def install_plugin(plugin: PinnedPlugin, home: Path) -> bool:
    """Install ``plugin`` into ``home/plugins``; True when the tree was (re)written."""
    if not plugin.source_dir.is_dir():
        raise PluginSyncError(f"vendored plugin missing: {plugin.source_dir}")
    plugins_root = home / "plugins"
    target = plugins_root / plugin.name
    stamp = plugin.stamp()
    if target.is_dir() and _read_stamp(target) == stamp:
        return False

    plugins_root.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{plugin.name}.", dir=plugins_root))
    try:
        work = staging / plugin.name
        shutil.copytree(plugin.source_dir, work, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        _apply_patches(work, plugin.patches())
        (work / STAMP_NAME).write_text(stamp + "\n", encoding="utf-8")
        retired = None
        if target.exists():
            retired = staging / f"{plugin.name}.old"
            os.replace(target, retired)
        try:
            os.replace(work, target)
        except OSError:
            if retired is not None:
                os.replace(retired, target)  # keep the previous install rather than none
            raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    logger.info("hermes plugin %s installed into %s (%d patches)", plugin.name, home, len(plugin.patches()))
    return True


def sync_channel_plugins(home: Path, plugins: Optional[list[PinnedPlugin]] = None) -> list[str]:
    """Install every pinned plugin into ``home``; returns the names that were (re)written."""
    written = []
    for plugin in plugins if plugins is not None else pinned_plugins():
        if install_plugin(plugin, home):
            written.append(plugin.name)
    return written


def seed_plugin_config(config: dict, plugins: Optional[list[PinnedPlugin]] = None) -> dict:
    """Enable the pinned plugins in a Hermes ``config.yaml`` mapping and forbid lazy network installs.

    A plugin the operator listed under ``plugins.disabled`` stays disabled.
    """
    names = [p.name for p in (plugins if plugins is not None else pinned_plugins())]
    section = config.get("plugins")
    if not isinstance(section, dict):
        section = {}
    enabled = list(section.get("enabled") or [])
    disabled = set(section.get("disabled") or [])
    for name in names:
        if name not in enabled and name not in disabled:
            enabled.append(name)
    section["enabled"] = enabled
    config["plugins"] = section

    installed = config.get(_LEFT_CORE_INSTALLED_KEY)
    config[_LEFT_CORE_INSTALLED_KEY] = sorted({*(installed if isinstance(installed, list) else ()), *names})

    security = config.get("security")
    if not isinstance(security, dict):
        security = {}
    security["allow_lazy_installs"] = False
    config["security"] = security
    return config


# ---------------------------------------------------------------------------
# Cloud-process access to plugin code (QR onboarding, credential probes).
# ---------------------------------------------------------------------------
# The cloud process imports a few plugin functions directly (Feishu / Weixin /
# DingTalk QR primitives, the Weixin config probe). Hermes core no longer has
# them, so they are loaded from the same patched install a home receives,
# under a private package name that cannot collide with Hermes' own plugin
# loader: ``kacrm_channel_plugins.<name>.<submodule>``.

CLOUD_PACKAGE = "kacrm_channel_plugins"


def _ensure_namespace() -> None:
    import sys
    import types

    if CLOUD_PACKAGE not in sys.modules:
        namespace = types.ModuleType(CLOUD_PACKAGE)
        namespace.__path__ = []  # a package with no files of its own
        sys.modules[CLOUD_PACKAGE] = namespace


def import_plugin_module(name: str, submodule: str, home: Path):
    """Import ``<plugin>.<submodule>`` from the patched install under ``home/plugins``.

    Installs (or refreshes) the plugin into ``home`` first, so the cloud runs
    exactly the code the gateways run.
    """
    import importlib
    import importlib.util
    import sys

    plugin = next((p for p in pinned_plugins() if p.name == name), None)
    if plugin is None:
        raise PluginSyncError(f"unknown channel plugin {name!r}")
    install_plugin(plugin, home)
    package = f"{CLOUD_PACKAGE}.{name}"
    if package not in sys.modules:
        _ensure_namespace()
        plugin_dir = home / "plugins" / name
        spec = importlib.util.spec_from_file_location(
            package, plugin_dir / "__init__.py", submodule_search_locations=[str(plugin_dir)],
        )
        if spec is None or spec.loader is None:
            raise PluginSyncError(f"cannot load plugin package {plugin_dir}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[package] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(package, None)
            raise
    return importlib.import_module(f"{package}.{submodule}")


def stale_installs(homes: Iterable[Path], plugins: Optional[list[PinnedPlugin]] = None) -> list[str]:
    """``<home>/plugins/<name>`` installs whose stamp differs from the pinned tree + patches, i.e. homes
    still running an older plugin (an install that failed is only logged). Missing installs are skipped:
    a home without a channel gets its plugins on its next configure."""
    stale = []
    for home in homes:
        for plugin in plugins if plugins is not None else pinned_plugins():
            target = Path(home) / "plugins" / plugin.name
            if target.is_dir() and _read_stamp(target) != plugin.stamp():
                stale.append(str(target))
    return stale


if __name__ == "__main__":  # deploy check: python -m hermes_cloud.app.hermes_plugin_sync <home-root>
    import sys

    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(os.environ.get("HERMES_HOME_ROOT", "~/.hermes"))
    root = root.expanduser()
    homes = [root, *sorted(p for p in (root / "profiles").glob("*") if p.is_dir())]
    found = stale_installs(homes)
    for path in found:
        print(f"STALE {path}")
    print(f"checked {len(homes)} homes; {len(found)} stale plugin installs")
    sys.exit(1 if found else 0)
