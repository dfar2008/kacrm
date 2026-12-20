# hermes-patches

Local patches applied on top of the `hermes` submodule at hermes_cloud
startup. The submodule tracks upstream
[`NousResearch/hermes-agent`](https://github.com/NousResearch/hermes-agent)
— currently **v1.0.4** (SHA `3158e0779`).

## Why

The `hermes` submodule points at upstream — we can't bump its pointer
to a local SHA (other machines cloning us would fail to resolve it),
and we can't push our fixes to upstream main. So our local changes live
as patch files here, and `hermes_cloud` reapplies them idempotently at
every boot.

## The 7 patches

They split by **upgrade-conflict risk**:

| File | Kind | Contents |
|------|------|----------|
| `10-hermes-capabilities.patch` | **purely additive** (new files only) | The cloud-grown hermes capabilities: `crm/` (CRM stack), `action_gateway/`, `memory/`, `trust/`, `tools/crm/` + `tools/crm_tools.py` + `tools/{surface_acl,scope}.py`, `agent/overlay_resolver.py`, `agent/tool_executor_cloud.py`, `gateway/platforms/api_server_cloud.py`, the bundled `skills/crm-*`, `plugins/cloud-approval/`, `plugins/web/*` and their tests. Upstream has none of these paths, so this patch **never conflicts on upgrade**. |
| `15-prune-upstream-skills.patch` | **deletes upstream files** | Removes unused upstream bundled skills under `skills/` so they aren't synced to profiles or listed in agent prompts. Generated with `git diff --binary` (pruned skills include binary assets). Can conflict if upstream renames/removes a pruned skill. |
| `20-gateway-cloud-hooks.patch` | modifies upstream | `gateway/run*.py`, `gateway/session_{api_turn,ingress}.py`, `gateway/stream_consumer*.py`, `gateway/authz_mixin.py`, `gateway/slash_commands_session.py`, `gateway/platforms/api_server*.py`, `plugins/platforms/email/adapter.py` — contextvars ACL propagation, multiplex adapter reload, peer-adapter push, origin headers, turn-timing taps (`messages.set_turn_meta`), email sender-role gate. |
| `25-cron-cloud-hooks.patch` | modifies upstream | `cron/scheduler*.py` — card-driven delivery: `deliver_render` jobs render their delivered message deterministically (`_DELIVER_RENDERERS`). |
| `30-agent-cloud-hooks.patch` | modifies upstream | `agent/*` (prompt builder, skill utils, tool executor, turn pipeline), `hermes_cli/config_defaults.py`, `tools/{clarify_tool,skill_manager_*,toolsets,web_tools}.py` — skills-cache fingerprint, surface-ACL hard-check + secret-file read guard, bundled-skills dir, latency taps. |
| `40-persistence-postgres.patch` | modifies upstream | `persistence_assembly.py` + a few `persistence/sqlite/*` read paths — the `persistence.provider: postgres` seam. The backend itself is `hermes_cloud/app/persistence_pg/` (upstream's SQLite repositories, unchanged, on one PostgreSQL schema per profile). |
| `50-upstream-tests.patch` | modifies upstream | `tests/*` adjustments for the above. |

Only patches 15/20/25/30/40/50 can conflict when upstream changes; `10`
is conflict-free by construction.

### Channel plugins (since v1.0)

Hermes v1.0 moved Feishu, Weixin, DingTalk and WeCom out of core into catalog
plugins. KaCRM vendors them pristine under `hermes-plugins/<name>/` at the
commits v1.0.4's `plugin-catalog` pins (`hermes-plugins/PINS`) and keeps its
changes in `hermes-plugin-patches/<name>/*.patch`.
`hermes_cloud/app/hermes_plugin_sync.py` copies each plugin into a profile's
`$HERMES_HOME/plugins/<name>/`, applies the patches and stamps the result. The
repository copy is never modified; regenerate a plugin patch as a diff against
the pristine `hermes-plugins/<name>/`.

## Mechanism

On `create_app()` startup, `hermes_cloud.app.hermes_patcher.ensure_hermes_patches_applied`
walks this directory in sorted order and for each `*.patch`:

1. `git apply --check --reverse` → already applied, skip.
2. Else `git apply --check` forward → clean state, apply it.
3. Else raise `PatchApplyError` — never silently run on a half-patched tree.

If the working tree is dirty or half-patched, the patcher hard-resets
the submodule to its gitlink target and reapplies from scratch.

## Regenerating patches (for maintainers)

After editing `hermes/` files:

```bash
./scripts/regen-hermes-patches.sh
```

This rebuilds all 7 patches from the current hermes working tree.
Commit the updated patch files plus any related hermes_cloud changes;
leave the hermes submodule pointer unchanged.

## Escape hatch

`HERMES_CLOUD_SKIP_PATCHES=1 python -m uvicorn ...` disables auto-apply.
Use only for debugging; normal operation always applies.

## Upgrading hermes

Plan and record for the current version:
[docs/2026-12-15-hermes-v1.0.4-upgrade-plan.md](../docs/2026-12-15-hermes-v1.0.4-upgrade-plan.md).

In short: bump the `hermes` submodule pointer to the new upstream tag,
then reapply. `10-hermes-capabilities.patch` always applies cleanly (new
files only). For `15`/`20`/`25`/`30`/`40`/`50`, `git apply --check` reports
any conflict against the exact upstream file; resolve by editing the
hermes tree and re-running `regen-hermes-patches.sh` (its per-patch file
lists must follow upstream's layout). Check the plugin pins against the new
`plugin-catalog/*.yaml`. Then run `scripts/upgrade-acceptance.sh`, the cloud
suite and KaCRM's overlay tests, and classify any failure (runner artifact /
pre-existing bug / real regression) before fixing.
