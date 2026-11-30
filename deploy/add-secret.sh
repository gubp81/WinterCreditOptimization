#!/usr/bin/env bash
# Store a secret in Secret Manager without it touching your shell history.
#
#   ./deploy/add-secret.sh NAME            # type or paste the value at a hidden prompt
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
project_args=(--quiet)
[[ -n "${PROJECT_ID:-}" ]] && project_args+=(--project="$PROJECT_ID")

# Typed at a terminal: read it hidden, single line (multi-line values come from a file).
value=""
if [[ "$source_file" == "-" && -t 0 ]]; then
  read -rsp "Value for $name (hidden), then Enter: " value
  echo >&2
  [[ -n "$value" ]] || { echo "No value entered; nothing stored." >&2; exit 1; }
fi

# Nothing before "versions add" may read stdin: a piped secret must reach that command.
gcloud "${project_args[@]}" services enable secretmanager.googleapis.com </dev/null >/dev/null
if ! gcloud "${project_args[@]}" secrets describe "$name" </dev/null >/dev/null 2>&1; then
  gcloud "${project_args[@]}" secrets create "$name" --replication-policy=automatic </dev/null >/dev/null
fi
if [[ -n "$value" ]]; then
  printf '%s' "$value" | gcloud "${project_args[@]}" secrets versions add "$name" --data-file=- >/dev/null
else
  gcloud "${project_args[@]}" secrets versions add "$name" --data-file="$source_file" >/dev/null
fi
echo "Added a new version of $name. Re-run ./deploy/deploy.sh to use it." >&2
