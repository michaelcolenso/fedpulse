#!/usr/bin/env bash
# Back up the pre-run state and persist the validated database to R2.
#
# Called by .github/workflows/nightly.yml after validation. The live object
# (R2_DB_KEY) is the one that matters: a failed history backup is logged as a
# warning and does not stop the validated state from being persisted, because
# earlier history/ snapshots remain and the new state has already passed
# validate_state.py. A failed live upload still fails the run.
#
# Usage: scripts/persist_state.sh [DB] [BEFORE_DB]
# Env:   R2_BUCKET, R2_DB_KEY, R2_ENDPOINT (required)
#        R2_RESTORED_ETAG  ETag of the live object when it was restored; when it
#                          still matches, the backup is a server-side copy
#                          instead of a second ~12 GB upload from the runner.
#        R2_RETRY_ATTEMPTS (default 3), R2_RETRY_DELAY seconds (default 30)
#        AWS_CLI           aws executable (default "aws"; tests use a stub)
set -euo pipefail

: "${R2_BUCKET:?R2_BUCKET is required}"
: "${R2_DB_KEY:?R2_DB_KEY is required}"
: "${R2_ENDPOINT:?R2_ENDPOINT is required}"

DB="${1:-data/fedpulse.db}"
BEFORE="${2:-data/fedpulse.before.db}"
ATTEMPTS="${R2_RETRY_ATTEMPTS:-3}"
DELAY="${R2_RETRY_DELAY:-30}"
AWS="${AWS_CLI:-aws}"
LIVE_URI="s3://${R2_BUCKET}/${R2_DB_KEY}"

retry() {
  local n=1
  until "$@"; do
    if [ "$n" -ge "$ATTEMPTS" ]; then
      echo "Giving up after ${n} attempts: $*" >&2
      return 1
    fi
    local wait=$((DELAY * n))
    echo "::warning::R2 transfer attempt ${n}/${ATTEMPTS} failed; retrying in ${wait}s: $*"
    sleep "$wait"
    n=$((n + 1))
  done
}

live_etag() {
  "$AWS" s3api head-object --bucket "$R2_BUCKET" --key "$R2_DB_KEY" \
    --endpoint-url "$R2_ENDPOINT" --output json 2>/dev/null \
    | python3 -c 'import json, sys; print(json.load(sys.stdin)["ETag"])' 2>/dev/null || true
}

if [ ! -f "$DB" ]; then
  echo "Validated database not found at ${DB}; refusing to persist." >&2
  exit 1
fi

if [ -f "$BEFORE" ]; then
  stamp=$(date -u +'%Y%m%dT%H%M%SZ')
  backup_uri="s3://${R2_BUCKET}/history/${stamp}-pre-run.db"
  backup_ok=0

  current_etag=$(live_etag)
  if [ -n "${R2_RESTORED_ETAG:-}" ] && [ "$current_etag" = "$R2_RESTORED_ETAG" ]; then
    echo "Live object unchanged since restore; backing up with a server-side copy."
    retry "$AWS" s3 cp "$LIVE_URI" "$backup_uri" --endpoint-url "$R2_ENDPOINT" \
      && backup_ok=1
  else
    echo "Live object changed or ETag unknown; uploading the local pre-run copy."
  fi

  if [ "$backup_ok" -ne 1 ]; then
    retry "$AWS" s3 cp "$BEFORE" "$backup_uri" --endpoint-url "$R2_ENDPOINT" \
      && backup_ok=1
  fi

  if [ "$backup_ok" -ne 1 ]; then
    echo "::warning::Pre-run backup to ${backup_uri} failed after retries; persisting the validated state anyway. Earlier history/ snapshots are unaffected."
  fi
fi

retry "$AWS" s3 cp "$DB" "$LIVE_URI" --endpoint-url "$R2_ENDPOINT"
echo "Persisted validated state to ${LIVE_URI}."
