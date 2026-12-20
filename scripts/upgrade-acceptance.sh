#!/usr/bin/env bash
# Upgrade-acceptance gate — run BEFORE merging any hermes submodule bump.
#
# hermes upgrades frequently; every bump risks silently dropping a cloud hook
# (v0.18 re-homed the platform adapters; earlier bumps broke sqlite persistence
# and set_turn_meta; v1.0 moved the channels into plugins and silently disabled
# the home_channel env bridge by renaming a cron symbol). This gate asserts the cloud↔hermes CONTRACTS still hold
# on the NEW hermes, so a regression goes red HERE instead of in production.
#
# Non-destructive: only imports + runs tests against the current tree. (Patch
# idempotency — "all 7 patches still apply to the new vanilla, 0 rejects" — is
# verified separately by scripts/regen-hermes-patches.sh + the reset→re-apply
# step in the upgrade runbook; see hermes-patches/README.md.)
#
# Usage:
#   ./scripts/upgrade-acceptance.sh
#
# Exit non-zero on ANY failure → do not merge the upgrade.
set -uo pipefail

repo_root="$(git rev-parse --show-toplevel)"
hermes_dir="$repo_root/hermes"
venv_py="$repo_root/.venv/bin/python"
export PYTHONPATH="$hermes_dir:$repo_root"
# Keep hermes' HERMES_HOME warning quiet + writes off the real profiles.
export HERMES_HOME="${HERMES_HOME:-$repo_root/.upgrade-acceptance-home}"
mkdir -p "$HERMES_HOME"

fail=0
step() { echo; echo "── $1 ────────────────────────────────────────────"; }
check() { if [ "$1" -ne 0 ]; then echo "❌ FAILED: $2"; fail=1; else echo "✅ $2"; fi; }

echo "======================================================================"
echo " Hermes upgrade-acceptance gate"
echo " hermes @ $(git -C "$hermes_dir" rev-parse --short HEAD 2>/dev/null || echo '?')"
echo "======================================================================"

# 1. Cross-surface acceptance suite (SPA / IM / Agent / persistence / clarify).
step "1/4 cross-surface acceptance suite (test_upgrade_acceptance_*.py)"
"$venv_py" -m pytest "$repo_root"/tests/hermes_cloud/test_upgrade_acceptance_*.py \
    "$repo_root"/tests/hermes_cloud/test_home_channel_env_bridge.py \
    "$repo_root"/tests/hermes_tools -q
check "$?" "acceptance suite (patches/adapters/agent/persistence/clarify)"

# 2. Postgres state-store contract: PG overrides still line up with upstream's
#    SQLite backend/holder, and the provider seam + turn-timing hook are wired.
step "2/4 postgres state-store contract"
"$venv_py" -m pytest "$repo_root"/tests/persistence_pg/test_state_store_contract.py -q
check "$?" "state-store contract"

# 3. Channel plugins (Hermes v1.0): every pinned plugin installs with its
#    KaCRM patch, and the hooks those patches carry still behave.
step "3/4 channel plugins (hermes-plugins + hermes-plugin-patches)"
"$venv_py" -m pytest "$repo_root"/tests/hermes_cloud/test_hermes_plugin_sync.py "$repo_root"/tests/channel_plugins -q
check "$?" "channel plugin install + hooks"

# 4. Key hermes unit tests our patches touch (clarify + turn-context nudge hydration).
step "4/4 patched-path hermes unit tests"
# Hermes' own conftest isolates HERMES_HOME per test and rejects I/O against an
# exported one, so these run without the gate's HERMES_HOME.
( cd "$hermes_dir" && env -u HERMES_HOME "$venv_py" -m pytest \
    tests/tools/test_clarify_tool.py \
    tests/agent/test_turn_context.py \
    tests/gateway/test_multiplex_channel_push.py \
    tests/gateway/test_multiplex_dm_authz.py \
    tests/gateway/test_multiplex_hot_reload.py \
    tests/gateway/test_cloud_v0216_integration.py -q )
check "$?" "clarify + turn_context + multiplex push/authz/reload + model routing unit tests"

echo
echo "======================================================================"
if [ "$fail" -ne 0 ]; then
    echo " ❌ UPGRADE ACCEPTANCE FAILED — do NOT merge the hermes bump."
    echo "    A cloud↔hermes contract regressed. Fix the re-homed hook /"
    echo "    signature before merging (see hermes-patches/README.md)."
    exit 1
fi
echo " ✅ UPGRADE ACCEPTANCE PASSED — cloud contracts intact on this hermes."
echo "======================================================================"
