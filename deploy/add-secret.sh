#!/usr/bin/env bash
# Store a secret in Secret Manager without it touching your shell history.
#
#   ./deploy/add-secret.sh NAME            # paste the value, then press Ctrl-D
#   ./deploy/add-secret.sh NAME FILE       # read the value from a file (e.g. a PEM key)
#   some-command | ./deploy/add-secret.sh NAME
#
# Then re-run ./deploy/deploy.sh so the function picks up the new version.
set -euo pipefail

ALLOWED=(GOOGLE_CLIENT_SECRET GOOGLE_REFRESH_TOKEN TESLA_REFRESH_TOKEN TESLA_PRIVATE_KEY
  TESLA_PROXY_TOKEN NOTIFY_URL NOTIFY_TOKEN)
name="${1:-}"
source_file="${2:--}"
if [[ ! " ${ALLOWED[*]} " == *" $name "* ]]; then
  echo "Usage: $0 NAME [FILE]   where NAME is one of: ${ALLOWED[*]}" >&2
  exit 1
fi

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ -f "$ROOT/deploy/config.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$ROOT/deploy/config.env"
  set +a
fi
project_args=()
[[ -n "${PROJECT_ID:-}" ]] && project_args=(--project="$PROJECT_ID")

if ! gcloud "${project_args[@]}" secrets describe "$name" >/dev/null 2>&1; then
  gcloud "${project_args[@]}" secrets create "$name" --replication-policy=automatic >/dev/null
fi
if [[ "$source_file" == "-" && -t 0 ]]; then
  echo "Paste the value for $name, then press Ctrl-D:" >&2
fi
gcloud "${project_args[@]}" secrets versions add "$name" --data-file="$source_file" >/dev/null
echo "Added a new version of $name. Re-run ./deploy/deploy.sh to use it." >&2
