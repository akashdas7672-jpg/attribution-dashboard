#!/usr/bin/env bash
# Boot script for the Railway service: fail-closed env guard, secret-file
# materialization from base64 env vars, then uvicorn.
set -euo pipefail

# --- Fail closed: a Railway deployment must never boot without the auth env. ---
if [ -n "${RAILWAY_ENVIRONMENT:-}" ]; then
  : "${SESSION_SECRET:?SESSION_SECRET is required on Railway}"
  : "${GOOGLE_CLIENT_ID:?GOOGLE_CLIENT_ID is required on Railway}"
  : "${GOOGLE_CLIENT_SECRET:?GOOGLE_CLIENT_SECRET is required on Railway}"
  : "${GOOGLE_REDIRECT_URI:?GOOGLE_REDIRECT_URI is required on Railway}"
  : "${ALLOWED_EMAIL_DOMAINS:?ALLOWED_EMAIL_DOMAINS is required on Railway}"
fi

# --- Secret files from env (the repo never contains them). ---
mkdir -p /app/secrets
chmod 700 /app/secrets

# Vertex / Drive service-account key (staged: matcher embeddings, SA Drive mode).
if [ -n "${GOOGLE_SA_KEY_B64:-}" ]; then
  printf '%s' "$GOOGLE_SA_KEY_B64" | base64 -d > /app/secrets/sa.json
  export GOOGLE_APPLICATION_CREDENTIALS=/app/secrets/sa.json
fi

# Drive OAuth client (staged: Drive owner auto-resolution in the submit flow).
if [ -n "${DRIVE_OAUTH_CLIENT_B64:-}" ]; then
  printf '%s' "$DRIVE_OAUTH_CLIENT_B64" | base64 -d > /app/secrets/oauth-client.json
  export GOOGLE_OAUTH_CLIENT_PATH=/app/secrets/oauth-client.json
fi

# Drive OAuth token: lives on the VOLUME so the in-process refresh that
# ingest/drive.py persists back to the file survives restarts. The env var only
# SEEDS it when absent; to rotate, re-authorize locally, update the var, then
# `railway ssh "rm /data/secrets/token.json"` and redeploy.
if [ -d /data ]; then
  mkdir -p /data/secrets && chmod 700 /data/secrets
  if [ -n "${DRIVE_TOKEN_B64:-}" ] && [ ! -f /data/secrets/token.json ]; then
    printf '%s' "$DRIVE_TOKEN_B64" | base64 -d > /data/secrets/token.json
  fi
  if [ -f /data/secrets/token.json ]; then
    export GOOGLE_OAUTH_TOKEN_PATH=/data/secrets/token.json
  fi
fi

# --- Import smoke: a missing module fails HERE, loudly in the deploy logs,
# instead of as a silent healthcheck timeout after uvicorn starts. web.api
# pulls web.auth / web.review / matcher at import time; ingest.clickup_write
# (-> ingest.clickup -> db.db, ingest.drive) is imported lazily at request
# time, so smoke it explicitly too. set -e turns any failure into a deploy
# failure with the full traceback.
python - <<'PYEOF'
import importlib
for mod in ("web.api", "ingest.clickup_write"):
    importlib.import_module(mod)
    print(f"[entrypoint] import smoke OK: {mod}")
PYEOF

# --- Title-index volume overlay: merge the image's git shards with any shards
# the weekly transcript sweep landed on the volume between deploys, then point
# the runtime at the merged dir. Git wins by shard key; volume-only (swept)
# shards survive the deploy. set -e fails the boot loudly if the merged dir is
# unhealthy — never serve an index whose meta and disk disagree.
if [ -n "${RAILWAY_ENVIRONMENT:-}" ] && [ -d /data ]; then
  echo "[entrypoint] merging title index onto the volume…"
  python scripts/seed_title_index_volume.py --dst /data/title_index
  export TITLE_INDEX_DIR=/data/title_index
fi

# --- Apply pending DB migrations BEFORE serving (root-cause fix for the is_automated
# outage). The read API runs PRAGMA query_only and NEVER migrates, so shipped code must
# not reach a request before its columns exist. db.init_db() is idempotent + additive
# (ALTER ... ADD COLUMN for any column in _MIGRATIONS the live DB lacks), against the same
# ATTRIBUTION_DB_PATH the API reads. `set -e` makes ANY failure here abort the boot with a
# visible traceback in the deploy logs — fail-fast, never serve a broken schema.
echo "[entrypoint] applying pending DB migrations (db.init_db)…"
python -m db.db
echo "[entrypoint] DB migrations applied."

exec uvicorn web.api:app --host 0.0.0.0 --port "${PORT:-8000}"
