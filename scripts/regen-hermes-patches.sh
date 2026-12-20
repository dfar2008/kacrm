#!/usr/bin/env bash
# Regenerate hermes-patches/*.patch from the current hermes/ working tree.
#
# Usage:
#   ./scripts/regen-hermes-patches.sh
#   HERMES_DIR=/path/to/worktree HERMES_BASE=<upstream-tag-or-sha> ./scripts/regen-hermes-patches.sh
#
# By default the patches are the diff of hermes/'s working tree against its
# HEAD (the upstream commit the submodule pins). HERMES_DIR points at another
# checkout (a port worktree); HERMES_BASE names the upstream commit to diff
# against when the port is committed on a branch above it.
#
# The 7 patches split by upgrade-conflict risk (see hermes-patches/README.md):
#   10-hermes-capabilities   — every NEW file (additive; never conflicts)
#   15-prune-upstream-skills — deletions of unused upstream bundled skills
#   20-gateway-cloud-hooks   — modifications to gateway/* upstream files
#   25-cron-cloud-hooks      — modifications to cron/* upstream files
#   30-agent-cloud-hooks     — modifications to agent/* + run_agent + cli
#   40-persistence-postgres  — the persistence provider seam (persistence_assembly.py, persistence/*)
#   50-upstream-tests        — modifications to upstream tests/*
#
# Workflow: edit hermes/ files, run this, commit the updated patch files.
set -euo pipefail

repo_root="$(git rev-parse --show-toplevel)"
hermes_dir="${HERMES_DIR:-$repo_root/hermes}"
base="${HERMES_BASE:-HEAD}"
patches_dir="$repo_root/hermes-patches"
cd "$hermes_dir"

# Upstream files we modify, grouped per patch. Anything modified outside
# these groups is a regen error — add it to a group or make a new patch.
# v1.0.4 (2026-12-15): feishu/weixin/dingtalk/wecom left core for the plugin
# repos (hermes-plugins/ + hermes-plugin-patches/); the turn runner split into
# gateway/run_turn_*.py and gateway/session_*.py; toolsets.py moved to
# tools/toolsets.py; session storage moved behind persistence_assembly.py
# (the old hermes_state.py dispatch is gone: patch 40 is now the postgres
# provider seam, see hermes_cloud/app/persistence_pg/).
gateway_files=(gateway/run.py gateway/stream_consumer.py gateway/stream_consumer_fallback.py gateway/authz_mixin.py
  gateway/platforms/api_server.py gateway/platforms/api_server_runs.py gateway/platforms/api_server_openai_routes.py
  gateway/platforms/api_server_response_admissions.py gateway/run_adapters.py gateway/run_inbound.py
  gateway/run_profile_home.py gateway/run_turn.py gateway/run_turn_persistence.py gateway/run_turn_progress.py
  gateway/run_turn_runner.py gateway/run_turn_runner_clarify_delivery.py gateway/session_api_turn.py
  gateway/session_ingress.py gateway/slash_commands_session.py plugins/platforms/email/adapter.py)
cron_files=(cron/scheduler.py cron/scheduler_delivery.py cron/scheduler_bookkeeping.py)
agent_files=(agent/chat_completion_helpers.py agent/conversation_loop.py agent/message_metadata.py agent/prompt_builder.py
  agent/session_persistence.py agent/skill_utils.py agent/system_prompt.py agent/tool_executor.py agent/turn_context.py
  agent/turn_final_response.py agent/turn_request_assembly.py agent/turn_response_check.py agent/turn_truncation.py
  agent/turn_usage.py hermes_cli/config_defaults.py tools/clarify_tool.py tools/skill_manager_guards.py
  tools/skill_manager_tool.py tools/toolsets.py tools/web_tools.py tools/registry.py)
persistence_files=(persistence_assembly.py persistence/sqlite/authority/subagents.py
  persistence/sqlite/conversation/_store/timeline.py persistence/sqlite/gateway/_hosted_store.py
  persistence/sqlite/gateway/hosted_room_attachments.py persistence/sqlite/gateway/hosted_rooms.py
  persistence/sqlite/housekeeping/maintenance.py persistence/sqlite/services.py)
test_files=(tests/agent/test_prompt_builder.py tests/agent/test_skills_index_format.py tests/agent/test_system_prompt.py
  tests/agent/test_turn_context.py tests/conftest.py tests/contracts/authority/test_coordination_contract.py
  tests/contracts/conversation/test_batch_append_progress_contract.py
  tests/contracts/conversation/test_rewind_refusal_text_contract.py tests/cron/test_blueprint_catalog.py
  tests/cron/test_scheduler.py tests/gateway/test_api_server_reasoning_stream.py tests/gateway/test_api_server_toolset.py
  tests/gateway/test_clarify_card_retire_on_timeout.py tests/gateway/test_clarify_send_timeout_ambiguity.py
  tests/gateway/test_email.py tests/hermes_cli/test_destructive_slash_confirm_gate.py tests/tools/test_cronjob_tools.py
  tests/tools/test_web_providers.py tests/tools/test_web_tools_config.py
  tests/agent/test_oneshot_footprint.py tests/gateway/test_adapter_authz_secret_scope.py
  tests/gateway/test_api_terminal_http.py tests/gateway/test_chat_completions_final_fallback.py
  tests/tools/test_web_keyless_fallback.py tests/tools/test_web_tools_tavily.py)

# Stage everything so new (untracked) files are visible to ``git diff --cached``.
git add -A

# --no-renames is REQUIRED: our additive files include empty ``__init__.py``
# package markers, and 15-prune deletes upstream skills that also contain
# empty ``__init__.py`` files. With rename detection on (git's default), an
# added empty file gets paired with a deleted empty file as a 100%-rename
# (R100), so it falls out of BOTH --diff-filter=A (patch 10 loses the add)
# and --diff-filter=D (patch 15 loses the delete). --no-renames forces the
# honest add/delete classification.
git diff --cached "$base" --no-renames --diff-filter=A                          > "$patches_dir/10-hermes-capabilities.patch"
# --binary: pruned upstream skills include binary assets (PDF templates,
# images) — without it git apply rejects the deletion patch.
git diff --cached "$base" --no-renames --binary --diff-filter=D -- skills/      > "$patches_dir/15-prune-upstream-skills.patch"
git diff --cached "$base" --no-renames --diff-filter=M -- "${gateway_files[@]}" > "$patches_dir/20-gateway-cloud-hooks.patch"
git diff --cached "$base" --no-renames --diff-filter=M -- "${cron_files[@]}" > "$patches_dir/25-cron-cloud-hooks.patch"
git diff --cached "$base" --no-renames --diff-filter=M -- "${agent_files[@]}" > "$patches_dir/30-agent-cloud-hooks.patch"
git diff --cached "$base" --no-renames --diff-filter=M -- "${persistence_files[@]}" > "$patches_dir/40-persistence-postgres.patch"
git diff --cached "$base" --no-renames --diff-filter=M -- "${test_files[@]}" > "$patches_dir/50-upstream-tests.patch"

# Guard: every modified upstream file must belong to a group, else its
# changes would silently leak nowhere.
grouped=$(printf '%s\n' "${gateway_files[@]}" "${cron_files[@]}" "${agent_files[@]}" "${persistence_files[@]}" "${test_files[@]}" | sort)
modified=$(git diff --cached "$base" --no-renames --diff-filter=M --name-only | sort)
ungrouped=$(comm -23 <(echo "$modified") <(echo "$grouped") || true)

# Guard: deletions only ever prune bundled skills. A deletion anywhere
# else means an upstream file got removed by accident — refuse rather
# than silently bake it into 15-prune-upstream-skills.patch.
deleted_outside=$(git diff --cached "$base" --no-renames --diff-filter=D --name-only | grep -v '^skills/' || true)

git reset >/dev/null

if [[ -n "${ungrouped// /}" ]]; then
    echo "ERROR: modified upstream files not in any patch group:" >&2
    echo "$ungrouped" >&2
    echo "Add them to a group in $0 or create a new patch." >&2
    exit 1
fi

if [[ -n "${deleted_outside// /}" ]]; then
    echo "ERROR: files deleted outside skills/ — refusing to regen:" >&2
    echo "$deleted_outside" >&2
    exit 1
fi

echo "Regenerated 7 patches under $patches_dir:"
ls -1 "$patches_dir"/*.patch

# Guard against silent content regression (see runbooks/hermes-patches-regen-checklist.md).
# Anchor check: shipped skills/tools must still appear in patch 10. If regen ran
# with a stale submodule working tree the diff would silently drop them (208c4fe 事故).
echo
echo "Verifying patch content anchors..."
if ! "$repo_root/scripts/verify-patch-content.sh"; then
    echo
    echo "========================================================================"
    echo "PATCHES ON DISK ARE INCOMPLETE — DO NOT COMMIT"
    echo "verify-patch-content.sh detected missing anchors."
    echo "Likely cause: submodule working tree was missing prior patch content."
    echo "Inspect 'git diff hermes-patches/' and re-read docs/runbooks/hermes-patches-regen-checklist.md."
    echo "========================================================================"
    exit 1
fi
