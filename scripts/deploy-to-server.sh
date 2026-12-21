#!/usr/bin/env bash
# Deploy hermes-cloud to the production server.
#
# Modes (env MODE):
#   source (default) — hermes_cloud shipped as plaintext .py
#   pyc              — hermes_cloud shipped as sourceless .pyc (encrypted-ish,
#                      built by build-pyc-artifact.sh)
#
# hermes/ ALWAYS ships pre-patched plaintext .py; the server runs the
# patcher OFF (HERMES_CLOUD_SKIP_PATCHES=1) so it never resets our tree.
# Since Hermes v1.0 the Feishu/Weixin/DingTalk/WeCom channels are plugins:
# hermes-plugins/ + hermes-plugin-patches/ ship too, and the cloud installs
# them into each profile home at spawn (hermes_cloud/app/hermes_plugin_sync.py).
#
# Pipeline (on --apply):
#   backup (code + pg_dump) -> stop -> rsync -> migrate -> SEED -> restart ->
#   VERIFY (/health 200 AND authenticated /crm/records/leads 200) ->
#   auto-rollback on any verify failure.
#
# Lessons baked in (2026-05-29 incident): prod's systemd start path never
# ran the seed, so business CRM modules were missing -> 404. And the old
# deploy only checked /health, missing the CRM breakage. This script now
# always seeds and always verifies real CRM before declaring success.
#
# DEFAULT IS DRY-RUN. Pass --apply to touch the server.
set -euo pipefail

_repo_root_early="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# Local connection settings (git-ignored). Values already in the environment win.
if [[ -f "$_repo_root_early/.env.kacrm-deploy" ]]; then
    while IFS='=' read -r _k _v; do
        [[ "$_k" =~ ^[A-Z_][A-Z0-9_]*$ ]] || continue
        [[ -n "${!_k:-}" ]] || export "$_k=$_v"
    done < "$_repo_root_early/.env.kacrm-deploy"
fi
SSH_KEY="${SSH_KEY:-$HOME/.ssh/kacrm_deploy}"
SSH_KEY="${SSH_KEY/#\~/$HOME}"
SSH_HOST="${SSH_HOST:-ubuntu@203.0.113.10}"
REMOTE="${REMOTE:-/opt/kacrm}"
MODE="${MODE:-source}"
SERVICE="${KACRM_REMOTE_SERVICE:-kacrm-cloud}"
DB_NAME="${KACRM_REMOTE_DATABASE:-hermes_crm}"
SSH="ssh -i $SSH_KEY -o ConnectTimeout=25"
RSH="ssh -i $SSH_KEY -o ConnectTimeout=25"

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo_root"
OUT="$repo_root/dist/deploy"
APPLY=0; [[ "${1:-}" == "--apply" ]] && APPLY=1
say(){ echo "[deploy] $*"; }

# ── 0. Only deploy what main has and CI has passed ────────────────────
# Production must run a reviewed, merged, CI-green commit: the current branch
# is main, nothing tracked is modified, HEAD is origin/main, and every check
# run GitHub has for that commit succeeded (.github/workflows/ci.yml).
# DRY-RUN only warns. ALLOW_UNVERIFIED_DEPLOY=1 overrides for an emergency.
deploy_gate() {
    local problems=() branch head remote_head checks
    branch="$(git rev-parse --abbrev-ref HEAD)"
    [[ "$branch" == "main" ]] || problems+=("current branch is '$branch', not main")
    git diff --quiet && git diff --cached --quiet \
        || problems+=("tracked files have uncommitted changes")
    head="$(git rev-parse HEAD)"
    if git fetch -q origin main 2>/dev/null; then
        remote_head="$(git rev-parse origin/main)"
        [[ "$head" == "$remote_head" ]] || problems+=("HEAD ${head:0:8} is not origin/main ${remote_head:0:8}")
    else
        problems+=("cannot fetch origin/main")
    fi
    if command -v gh >/dev/null 2>&1; then
        # One line per check run: "<status> <conclusion> <name>".
        if checks="$(gh api "repos/{owner}/{repo}/commits/$head/check-runs" \
                --jq '.check_runs[] | "\(.status) \(.conclusion) \(.name)"' 2>/dev/null)"; then
            if [[ -z "$checks" ]]; then
                problems+=("no CI checks reported for ${head:0:8}")
            else
                while read -r status conclusion name; do
                    [[ "$status" == "completed" && "$conclusion" =~ ^(success|skipped|neutral)$ ]] \
                        || problems+=("CI check '$name' is $status/$conclusion")
                done <<< "$checks"
            fi
        else
            problems+=("cannot read CI status from GitHub (gh api failed)")
        fi
    else
        problems+=("gh CLI not found; cannot verify CI")
    fi
    if (( ${#problems[@]} == 0 )); then
        say "gate: main @ ${head:0:8}, clean, pushed, CI green"
        return 0
    fi
    for p in "${problems[@]}"; do say "gate: $p"; done
    if [[ "${ALLOW_UNVERIFIED_DEPLOY:-0}" == "1" ]]; then
        say "gate: ALLOW_UNVERIFIED_DEPLOY=1 — continuing anyway"
    elif [[ "$APPLY" == "1" ]]; then
        echo "FATAL: deploy gate failed (merge to main and wait for CI, or set ALLOW_UNVERIFIED_DEPLOY=1)" >&2
        exit 1
    else
        say "gate: DRY-RUN continues; --apply would stop here"
    fi
}
deploy_gate

# ── 1. Verify + stage hermes/ (pre-patched v1.0.4, from live tree) ────
HERMES_VERSION="1.0.4"
HERMES_SHA="3158e0779add50282a6fa69e16e4eb2a26a9a623"
src_hermes="$repo_root/hermes"
[[ "$(git -C "$src_hermes" rev-parse HEAD)" == "$HERMES_SHA" ]] \
    || { echo "FATAL: hermes/ not at v$HERMES_VERSION (${HERMES_SHA:0:8})" >&2; exit 1; }
[[ "$(git -C "$repo_root" ls-tree HEAD hermes | awk '{print $3}')" == "$HERMES_SHA" ]] \
    || { echo "FATAL: committed hermes gitlink is not v$HERMES_VERSION" >&2; exit 1; }
grep -q "surface ACL hard-check" "$src_hermes/agent/tool_executor.py" \
    || { echo "FATAL: hermes/ not patched (patch 30 hook missing)" >&2; exit 1; }
grep -q '"postgres"' "$src_hermes/persistence_assembly.py" \
    || { echo "FATAL: hermes/ not patched (patch 40 postgres provider missing)" >&2; exit 1; }
for plugin in feishu weixin dingtalk wecom; do
    [[ -f "$repo_root/hermes-plugins/$plugin/plugin.yaml" ]] \
        || { echo "FATAL: hermes-plugins/$plugin missing" >&2; exit 1; }
done
[[ "$(find "$src_hermes" -name '*.rej' | wc -l | tr -d ' ')" == "0" ]] \
    || { echo "FATAL: stray .rej in hermes/" >&2; exit 1; }

# Hermes resolves packaged version/update ownership from an install stamp.
# Production has no .git and is updated by this deployment pipeline.
mkdir -p "$OUT"
"$repo_root/.venv/bin/python" "$src_hermes/scripts/write_install_stamp.py" \
    --output "$OUT/install-stamp.json" \
    --commit "$(git -C "$src_hermes" rev-parse HEAD)" \
    --base-version "$HERMES_VERSION" --distance 0 --dirty \
    --source ci --update-mechanism external

# ── 2. Stage hermes_cloud (source .py or .pyc) ────────────────────────
if [[ "$MODE" == "pyc" ]]; then
    say "MODE=pyc — building sourceless .pyc artifact"
    "$repo_root/scripts/build-pyc-artifact.sh" >/dev/null
    hc_src="$OUT/hermes_cloud/"
else
    say "MODE=source — shipping hermes_cloud as plaintext .py"
    hc_src="$repo_root/hermes_cloud/"
fi

# ── 2b. Build frontend (Vite SPA) ─────────────────────────────────────
# The SPA is served as static files by the backend; without rebuilding,
# frontend code changes (e.g. menu visibility) never reach prod even if
# the .py is synced. Build now so dist/ is ready to ship.
say "build frontend (npm run build)"
( cd "$repo_root/frontend" && npm run build 2>&1 | tail -3 ) \
    || { echo "FATAL: frontend build failed" >&2; exit 1; }
[[ -f "$repo_root/frontend/dist/index.html" ]] \
    || { echo "FATAL: frontend/dist/index.html missing after build" >&2; exit 1; }

cat <<EOF

[deploy] ───────────── PLAN (MODE=$MODE) ─────────────
  target : $SSH_HOST:$REMOTE
  hermes/      <- pre-patched v$HERMES_VERSION plaintext (--delete, excl .git)
  hermes-plugins/, hermes-plugin-patches/ <- pinned channel plugins (--delete)
  install stamp<- v$HERMES_VERSION provenance; deployment owns updates
  runtime deps : targeted v$HERMES_VERSION + channel-plugin pins (RUNTIME_DEPS)
  hermes_cloud/<- $([[ "$MODE" == pyc ]] && echo ".pyc artifact" || echo "source .py") (--delete)
  frontend/dist/<- built SPA (--delete; rebuilds index hash, hard-reload invalidates)
  alembic/, scripts/ <- synced (no --delete)
  .env         <- HERMES_CLOUD_SKIP_PATCHES=1
  migrate      : alembic upgrade head (BEFORE seed; SKIP_MIGRATE=1 to skip)
  seed         : hermes.crm.seed (idempotent: modules/roles/grants)
  systemd unit : deploy/kacrm-cloud.service -> /etc/systemd/system (only when SERVICE=kacrm-cloud)
  agent store  : .env KACRM_STATE_DATABASE_URL <- ALEMBIC_DATABASE_URL when unset (direct, not pgbouncer)
  stop         : sudo systemctl stop $SERVICE before syncing / migration
  restart      : sudo systemctl restart $SERVICE
  verify       : /health==200 AND Bearer /crm/records/leads==200  (else AUTO-ROLLBACK)
  backup       : hermes/ + hermes_cloud/ -> .bak-<ts>, pg_dump $DB_NAME
EOF

if [[ "$APPLY" != "1" ]]; then
    echo; say "DRY-RUN. Re-run with --apply."
    exit 0
fi

ts="$(date +%Y%m%d-%H%M%S)"

# ── 3. Backup (code + DB) ─────────────────────────────────────────────
# 备份保留份数(留最新 N 份,旧的自动清,免撑满磁盘)。可用 KEEP_BACKUPS 覆盖。
KEEP_BACKUPS="${KEEP_BACKUPS:-5}"
say "backup -> .bak-$ts + pg_dump (rotate: keep latest $KEEP_BACKUPS)"
$SSH "$SSH_HOST" "cd '$REMOTE' && cp -a hermes 'hermes.bak-$ts' && cp -a hermes_cloud 'hermes_cloud.bak-$ts' && sudo -u postgres pg_dump $DB_NAME > ~/${DB_NAME}_predeploy-$ts.sql && echo '  backed up code + db'"
# 轮转:每类备份只留最新 N 份,删更旧的(hermes.bak / hermes_cloud.bak 在 \$REMOTE;pg_dump 在 ~)。
$SSH "$SSH_HOST" "cd '$REMOTE' && \
  ls -d hermes.bak-* 2>/dev/null | sort -r | tail -n +\$(( $KEEP_BACKUPS + 1 )) | xargs -r rm -rf && \
  ls -d hermes_cloud.bak-* 2>/dev/null | sort -r | tail -n +\$(( $KEEP_BACKUPS + 1 )) | xargs -r rm -rf && \
  ls ~/${DB_NAME}_predeploy-*.sql 2>/dev/null | sort -r | tail -n +\$(( $KEEP_BACKUPS + 1 )) | xargs -r rm -f && \
  echo \"  rotated backups (kept latest $KEEP_BACKUPS); disk: \$(df -h / | awk 'NR==2{print \$4\" free\"}')\""

rollback() {
    trap - ERR  # never recursively retry a failed rollback
    say "!!! AUTO-ROLLBACK (restore .bak-$ts) !!!"
    $SSH "$SSH_HOST" "cd '$REMOTE' && rm -rf hermes hermes_cloud && mv 'hermes.bak-$ts' hermes && mv 'hermes_cloud.bak-$ts' hermes_cloud && sudo systemctl restart $SERVICE && echo '  rolled back to pre-deploy code'"
}

# A running gateway can hold agent_sessions then agent_messages while the
# migration needs both exclusively. Stop the service (including its gateway
# children) before replacing source files or taking schema locks.
say "stop $SERVICE for code sync and migration"
$SSH "$SSH_HOST" "sudo systemctl stop $SERVICE"
# Restore service/code on any subsequent unhandled failure, including rsync.
trap 'deploy_status=$?; trap - ERR; rollback; exit "$deploy_status"' ERR

# ── 4. rsync code ─────────────────────────────────────────────────────
say "rsync hermes/ (pre-patched)"
rsync -az --delete --exclude='.git' --exclude='/.hermes/' --exclude='/.venv/' --exclude='/node_modules/' --exclude='/test_durations.json' --exclude='__pycache__' --exclude='*.pyc' -e "$RSH" "$src_hermes/" "$SSH_HOST:$REMOTE/hermes/"
rsync -az -e "$RSH" "$OUT/install-stamp.json" "$SSH_HOST:$REMOTE/hermes/install-stamp.json"
say "rsync hermes-plugins/ + hermes-plugin-patches/ (channel plugins)"
rsync -az --delete --exclude='__pycache__' --exclude='/*/tests/' -e "$RSH" "$repo_root/hermes-plugins/" "$SSH_HOST:$REMOTE/hermes-plugins/"
rsync -az --delete -e "$RSH" "$repo_root/hermes-plugin-patches/" "$SSH_HOST:$REMOTE/hermes-plugin-patches/"
say "rsync hermes_cloud/ ($MODE)"
rsync -az --delete --exclude='__pycache__' -e "$RSH" "$hc_src" "$SSH_HOST:$REMOTE/hermes_cloud/"
say "rsync frontend/dist/ (built SPA)"
$SSH "$SSH_HOST" "mkdir -p '$REMOTE/frontend/dist'"
rsync -az --delete -e "$RSH" "$repo_root/frontend/dist/" "$SSH_HOST:$REMOTE/frontend/dist/"
say "rsync alembic/ + scripts/"
rsync -az --exclude='__pycache__' -e "$RSH" "$repo_root/alembic/" "$SSH_HOST:$REMOTE/alembic/"
rsync -az --exclude='__pycache__' -e "$RSH" "$repo_root/scripts/" "$SSH_HOST:$REMOTE/scripts/"

# Cloud keeps its own mixed venv: never run uv sync here (it removes
# editable-installed Hermes dependencies). Install only new runtime imports:
# Hermes gates its own pins on Python 3.14, and the channel plugins' pins come
# from hermes-plugins/<name>/pyproject.toml.
RUNTIME_DEPS="truststore==0.10.5 snowballstemmer==3.1.1 tomli-w==1.2.0 'nemo-relay>=0.11,<0.12' \
defusedxml==0.7.1 qrcode==7.4.2 lark-oapi==1.7.5 dingtalk-stream==0.24.3 alibabacloud-dingtalk==2.2.65 \
'websockets>=15.0.1,<16' 'cryptography>=50.0.0,<51'"
# The service is already stopped here, so a slow index means downtime: KACRM_REMOTE_PIP_INDEX names a
# nearby mirror (e.g. the cloud provider's internal one), and the install is bounded by a timeout.
PIP_INDEX_ARGS=""
[[ -n "${KACRM_REMOTE_PIP_INDEX:-}" ]] && PIP_INDEX_ARGS="--index-url ${KACRM_REMOTE_PIP_INDEX}"
say "ensure v$HERMES_VERSION runtime dependencies${KACRM_REMOTE_PIP_INDEX:+ (index: $KACRM_REMOTE_PIP_INDEX)}"
$SSH "$SSH_HOST" "cd '$REMOTE' && export UV_HTTP_TIMEOUT=120 && \
    if command -v uv >/dev/null 2>&1; then \
        timeout 600 uv pip install --python .venv/bin/python $PIP_INDEX_ARGS $RUNTIME_DEPS; \
    elif [ -x /home/ubuntu/.local/bin/uv ]; then \
        timeout 600 /home/ubuntu/.local/bin/uv pip install --python .venv/bin/python $PIP_INDEX_ARGS $RUNTIME_DEPS; \
    else \
        timeout 600 .venv/bin/python -m pip install $PIP_INDEX_ARGS $RUNTIME_DEPS; \
    fi" || { say "runtime dependency install failed or timed out"; rollback; exit 1; }

# ── 4c. Sync bundled skills → per-profile copies (defeat curator shadow) ──
# Per-profile skill copies (~/.kacrm/profiles/*/skills/) shadow the bundled
# hermes/skills/ ones and never auto-update, so edits to a bundled skill never
# reach a running profile's agent (2026-06-21 incident: schema-evolution ai_fill
# guidance shipped but the agent kept reading its stale profile copy). Refresh
# only system skills present in both; profile-only skills are left untouched.
# The subsequent `systemctl restart kacrm-cloud` reloads agent tool code so new
# tool params (e.g. ai_fill) take effect too. Non-fatal.
say "sync bundled skills → per-profile copies"
# Profiles live under the cloud's HERMES_HOME_ROOT (.env); PROFILES_ROOT overrides.
$SSH "$SSH_HOST" "cd '$REMOTE' && root='${PROFILES_ROOT:-}'; \
    [ -n \"\$root\" ] || root=\"\$(grep -m1 '^HERMES_HOME_ROOT=' .env | cut -d= -f2-)/profiles\"; \
    [ \"\$root\" != /profiles ] || root=/home/ubuntu/.kacrm/profiles; \
    bash scripts/sync-profile-skills.sh \"\$root\" '$REMOTE/hermes/skills'" \
    || say "  skill sync non-fatal failure (continuing)"

# ── 4d. Ensure mmx-cli (MiniMax CLI) — web_search backend ─────────────
# The `minimax` web_search provider shells out to `mmx search query`. Install
# the CLI globally if missing (idempotent). MiniMax-hosted search avoids the
# scraping/anti-bot fragility of Baidu. Non-fatal — Baidu remains the fallback.
say "ensure mmx-cli (MiniMax CLI web search)"
$SSH "$SSH_HOST" "if ! command -v mmx >/dev/null 2>&1; then sudo npm install -g mmx-cli >/dev/null 2>&1; fi; mmx --version 2>/dev/null || true" \
    || say "  mmx-cli ensure non-fatal failure (Baidu fallback)"

# ── 4e. Sync systemd unit (source of truth: deploy/kacrm-cloud.service) ──
# The unit was historically hand-provisioned on the box and lived nowhere in
# the repo, so its TimeoutStopSec could silently drift below the cloud
# supervisor's scale-to-zero drain budget (_drain_active_agents: 30s + 15s
# margin ≈ 45s) — and a restart mid-drain would SIGKILL in-flight sessions,
# exactly what the feature avoids. Ship it from the repo, install diff-gated:
# only overwrite + daemon-reload when it actually differs, so the step-7
# restart picks up any change. Backs up the old unit. Non-fatal.
if [[ "$SERVICE" != "kacrm-cloud" ]]; then
    say "  SERVICE=$SERVICE — the repo unit describes kacrm-cloud; leaving the server's unit alone"
elif [[ -f "$repo_root/deploy/kacrm-cloud.service" ]]; then
    say "sync systemd unit (deploy/kacrm-cloud.service, diff-gated)"
    rsync -az -e "$RSH" "$repo_root/deploy/kacrm-cloud.service" "$SSH_HOST:/tmp/kacrm-cloud.service.staged"
    $SSH "$SSH_HOST" "
        if ! sudo cmp -s /tmp/kacrm-cloud.service.staged /etc/systemd/system/kacrm-cloud.service; then
            sudo cp -a /etc/systemd/system/kacrm-cloud.service /etc/systemd/system/kacrm-cloud.service.bak-$ts 2>/dev/null || true
            sudo cp /tmp/kacrm-cloud.service.staged /etc/systemd/system/kacrm-cloud.service
            sudo systemctl daemon-reload
            echo \"  unit changed -> installed + daemon-reload (TimeoutStopUSec now: \$(systemctl show kacrm-cloud -p TimeoutStopUSec --value))\"
        else
            echo '  unit unchanged'
        fi
        rm -f /tmp/kacrm-cloud.service.staged" \
        || say "  systemd unit sync non-fatal failure (continuing)"
else
    say "  deploy/kacrm-cloud.service missing — skipping unit sync"
fi

# ── 5. env: patcher off ───────────────────────────────────────────────
$SSH "$SSH_HOST" "cd '$REMOTE' && (grep -q '^HERMES_CLOUD_SKIP_PATCHES=' .env && sed -i 's/^HERMES_CLOUD_SKIP_PATCHES=.*/HERMES_CLOUD_SKIP_PATCHES=1/' .env || echo 'HERMES_CLOUD_SKIP_PATCHES=1' >> .env)"

# ── 5a. env: agent store DSN (Hermes v1.0 postgres provider) ──────────
# The store keeps a session-level search_path per profile schema, which a
# transaction-pooling pgbouncer would hand to other clients. Point it at the
# direct connection (the one migrations use) unless one is configured.
$SSH "$SSH_HOST" "cd '$REMOTE' && if ! grep -q '^KACRM_STATE_DATABASE_URL=' .env; then \
    direct=\$(grep -m1 '^ALEMBIC_DATABASE_URL=' .env | cut -d= -f2-); \
    if [ -n \"\$direct\" ]; then echo \"KACRM_STATE_DATABASE_URL=\$direct\" >> .env && echo '  KACRM_STATE_DATABASE_URL <- ALEMBIC_DATABASE_URL'; \
    else echo '  WARNING: no ALEMBIC_DATABASE_URL; set KACRM_STATE_DATABASE_URL to a direct (non-pgbouncer) DSN'; fi; \
  else echo '  KACRM_STATE_DATABASE_URL already set'; fi" || { say "agent store DSN setup failed"; rollback; exit 1; }

# ── 5b. MIGRATE DB to head (BEFORE seed/restart) ──────────────────────
# 历史坑:过去 deploy 只 rsync 迁移文件、不执行,prod 库滞后 → 新代码撞旧
# schema 报 500(自定义模块/附件落库/归档)。现在部署即升库。
# 顺序:在 seed 之前(seed 往迁移建的表里写),在 restart 之前(新代码起来
# 时 schema 已就位)。DB 已在 step 3 pg_dump 备份。
# alembic 每个迁移走独立事务(transactional DDL),失败的那个自动回滚;
# 失败时回滚代码并重启旧服务；迁移失败的事务自动回滚。
# SKIP_MIGRATE=1 可跳过(纯代码 hotfix,确知无新迁移时)。
if [[ "${SKIP_MIGRATE:-0}" != "1" ]]; then
    say "alembic upgrade head (DB migrate before seed)"
    $SSH "$SSH_HOST" "cd '$REMOTE' && set -o pipefail && set -a && . ./.env >/dev/null 2>&1 && set +a && \
        echo \"  current: \$(.venv/bin/python -m alembic current 2>/dev/null | tail -1)\" && \
        echo \"  heads:   \$(.venv/bin/python -m alembic heads 2>/dev/null | tail -1)\" && \
        .venv/bin/python -m alembic upgrade head 2>&1 | tail -10" \
        || { say "❌ alembic upgrade failed — DB 维持原状(pg_dump 在 ~/${DB_NAME}_predeploy-$ts.sql);回滚代码并中止"; rollback; exit 1; }
else
    say "SKIP_MIGRATE=1 — 跳过 alembic upgrade(纯代码部署)"
fi

# ── 6. SEED (idempotent: admin + collections/modules + field/view metadata) ─
# Seed from the canonical Hermes CRM implementation after migration.
say "seed (hermes.crm.seed)"
$SSH "$SSH_HOST" "cd '$REMOTE' && set -o pipefail && set -a && . ./.env >/dev/null 2>&1 && set +a && export PYTHONPATH=\$PWD:\$PWD/hermes && export HERMES_CRM_DATABASE_URL=\"\${ALEMBIC_DATABASE_URL:-\${HERMES_CRM_DATABASE_URL:-}}\" && .venv/bin/python -c 'from hermes.crm.seed import seed; seed()' 2>&1 | tail -6" || { say "seed failed"; rollback; exit 1; }

# ── 7. restart ────────────────────────────────────────────────────────
say "restart $SERVICE"
$SSH "$SSH_HOST" "sudo systemctl restart $SERVICE" || { rollback; exit 1; }

# Poll for the app to actually SERVE /health before verifying. The cloud
# takes ~30-40s to boot (hermes patch apply + per-profile subprocess
# adoption) — far longer than a fixed `sleep 14`, which made the CRM
# verify race a still-starting server and false-fail -> needless rollback
# (2026-06-04 incident). Wait up to 90s for a real 200 instead.
say "wait for :8765/health to serve 200 (up to 90s)"
$SSH "$SSH_HOST" 'for i in $(seq 1 30); do c=$(curl -s -o /dev/null -w %{http_code} -m 5 http://localhost:8765/health 2>/dev/null); [ "$c" = "200" ] && { echo "ready after $((i*3))s"; exit 0; }; sleep 3; done; echo "NOT READY after 90s (last=$c)"; exit 1' \
    || { say "server did not become ready in 90s"; rollback; exit 1; }

# ── 8. VERIFY real CRM (auto-rollback on fail) ────────────────────────
say "verify /health + authenticated /crm/records/leads"
# Heredoc fed to a remote `bash -s`, output captured via a temp file
# (heredoc inside $() confuses the parser). Quoted 'REMOTE' = no local
# expansion; the remote bash evaluates $key etc.
_vtmp="$(mktemp)"
$SSH "$SSH_HOST" "DB_NAME='$DB_NAME' bash -s" > "$_vtmp" <<'REMOTE'
h=$(curl -s -o /dev/null -w '%{http_code}' http://localhost:8765/health)
key=$(sudo -u postgres psql -d "$DB_NAME" -tAc "SELECT api_key FROM users WHERE is_admin=TRUE ORDER BY id LIMIT 1;" | tr -d '[:space:]')
c=$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $key" 'http://localhost:8765/crm/records/leads?limit=1')
m=$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $key" 'http://localhost:8765/crm/modules')
echo "health=$h crm_records=$c crm_modules=$m"
REMOTE
verify="$(cat "$_vtmp")"; rm -f "$_vtmp"
say "  $verify"
pycount="$($SSH "$SSH_HOST" "find $REMOTE/hermes_cloud -name '*.py' | wc -l | tr -d ' '" || true)"
# Channel plugins: a patch that fails to apply is only logged by the cloud, and the profile keeps
# running the previous plugin. Compare every installed plugin's stamp with the shipped one.
plugin_check="$($SSH "$SSH_HOST" "cd '$REMOTE' && root=\$(grep -m1 '^HERMES_HOME_ROOT=' .env | cut -d= -f2-); \
    PYTHONPATH=\$PWD .venv/bin/python -m hermes_cloud.app.hermes_plugin_sync \"\${root:-\$HOME/.hermes}\" 2>&1 | tail -8" || true)"
if [[ "$verify" == *"health=200"* && "$verify" == *"crm_records=200"* && "$verify" == *"crm_modules=200"* ]]; then
    say "✅ DEPLOY OK (MODE=$MODE) — CRM verified: $verify"
    say "   channel plugins: ${plugin_check##*$'\n'}"
    if [[ "$plugin_check" == *STALE* ]]; then
        say "   ⚠️  some profiles still run an older channel plugin (install failed; see uvicorn.log):"
        printf '%s\n' "$plugin_check" | grep STALE | sed 's/^/[deploy]      /'
    fi
    say "   server hermes_cloud .py count: $pycount  (source mode expects >0; pyc mode expects 0)"
    say "   first deploy of v1.0.4: copy legacy agent sessions into the profile stores once profiles"
    say "   have restarted on persistence.provider=postgres (read-only on the old tables, idempotent):"
    say "     ssh $SSH_HOST \"cd $REMOTE && set -a && . ./.env && set +a && \\"
    say "       .venv/bin/python scripts/migrate_agent_sessions_to_profile_stores.py --dsn \\\"\\\$KACRM_STATE_DATABASE_URL\\\" --dry-run\"   # then without --dry-run"
else
    say "❌ VERIFY FAILED: $verify"
    rollback
    exit 1
fi
