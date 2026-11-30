#!/usr/bin/env bash
# Deploy the HydroQC Winter Credit reconciler to Google Cloud (works in Cloud Shell).
#
#   cp deploy/config.env.example deploy/config.env   # fill in; never commit it
#   ./deploy/add-secret.sh GOOGLE_CLIENT_SECRET       # once per secret (see README)
#   ./deploy/deploy.sh
#
# Safe to re-run: do it after changing config.env or adding a new secret version.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONFIG="${1:-$ROOT/deploy/config.env}"
if [[ ! -f "$CONFIG" ]]; then
  echo "Missing $CONFIG - copy deploy/config.env.example and fill it in." >&2
  exit 1
fi
set -a
# shellcheck disable=SC1090
source "$CONFIG"
set +a

: "${PROJECT_ID:?Set PROJECT_ID in $CONFIG}"
REGION="${REGION:-us-central1}"
FIRESTORE_LOCATION="${FIRESTORE_LOCATION:-nam5}"
FUNCTION_NAME="${FUNCTION_NAME:-hydroqc-reconciler}"
PYTHON_RUNTIME="${PYTHON_RUNTIME:-python313}"
RECONCILE_SCHEDULE="${RECONCILE_SCHEDULE:-*/5 * * 11,12,1,2,3 *}"
KEEPALIVE_SCHEDULE="${KEEPALIVE_SCHEDULE:-0 12 1 * *}"
SCHEDULER_TIME_ZONE="${SCHEDULER_TIME_ZONE:-America/Toronto}"
RUNTIME_SA="${RUNTIME_SA_NAME:-hydroqc-runtime}@${PROJECT_ID}.iam.gserviceaccount.com"
SCHEDULER_SA="${SCHEDULER_SA_NAME:-hydroqc-scheduler}@${PROJECT_ID}.iam.gserviceaccount.com"
BUILD_SA="${BUILD_SA_NAME:-hydroqc-build}@${PROJECT_ID}.iam.gserviceaccount.com"

# Plain settings passed to the function as environment variables (no secrets here).
RUNTIME_VARS=(
  AUTOMATION_ENABLED DRY_RUN PAUSE_UNTIL HQ_API_URL HQ_OFFER HQ_REFRESH_MINUTES TIMEZONE STATE_COLLECTION
  PEAK_HOURS ANCHOR_MORNING_LEAD_H ANCHOR_MORNING_HOURS ANCHOR_EVENING_LEAD_H ANCHOR_EVENING_HOURS
  PREHEAT_START MAX_TEMP_C PREHEAT_DELTA_C MIN_TEMP_C SETBACK_MODE
  NOTICE_SETBACK NOTICE_SETBACK_MAX_HOURS NOTICE_SKIP_PEAK_HOURS ENFORCE_PHASES
  RESTORE_C TOLERANCE_C NOTIFY_ON_NEW_EVENT
  NEST_ENABLED NEST_PROJECT_ID NEST_DEVICE_ID GOOGLE_CLIENT_ID GOOGLE_TOKEN_URL NEST_API_BASE
  TESLA_MODE TESLA_VIN TESLA_CLIENT_ID TESLA_TOKEN_URL TESLA_API_BASE TESLA_PROXY_URL
  TESLA_WAKE_TIMEOUT_S TESLA_RESUME_GRACE_MINUTES TESLA_HOLD_DURING_EVENT TESLA_ANCHOR_CHARGE
)
# Secrets mounted from Secret Manager (secret name = variable name) when they have a version.
SECRET_VARS=(
  GOOGLE_CLIENT_SECRET GOOGLE_REFRESH_TOKEN TESLA_REFRESH_TOKEN TESLA_PRIVATE_KEY
  TESLA_PROXY_TOKEN NOTIFY_URL NOTIFY_TOKEN
)

gcloud() { command gcloud --project="$PROJECT_ID" --quiet "$@"; }

echo "==> Enabling APIs"
SERVICES=(cloudfunctions.googleapis.com run.googleapis.com cloudbuild.googleapis.com
  artifactregistry.googleapis.com cloudscheduler.googleapis.com firestore.googleapis.com
  secretmanager.googleapis.com iam.googleapis.com)
if [[ "${NEST_ENABLED:-true}" != "false" ]]; then
  # Nest calls count against the OAuth client's project. This covers the usual case,
  # a client in PROJECT_ID; enable the API in the client's project if it lives elsewhere.
  SERVICES+=(smartdevicemanagement.googleapis.com)
fi
gcloud services enable "${SERVICES[@]}"

echo "==> Firestore (default) database"
if ! gcloud firestore databases describe --database="(default)" >/dev/null 2>&1; then
  gcloud firestore databases create --location="$FIRESTORE_LOCATION" --type=firestore-native
fi

echo "==> Service accounts"
created=0
for sa in "$RUNTIME_SA" "$SCHEDULER_SA" "$BUILD_SA"; do
  if ! gcloud iam service-accounts describe "$sa" >/dev/null 2>&1; then
    gcloud iam service-accounts create "${sa%%@*}" --display-name="HydroQC ${sa%%@*}"
    created=1
  fi
done
if ((created)); then
  echo "    waiting 60 s: IAM needs a moment before new service accounts can be used"
  sleep 60
fi
bind_role() {
  gcloud projects add-iam-policy-binding "$PROJECT_ID" \
    --member="serviceAccount:$1" --role="$2" --condition=None >/dev/null
}
bind_role "$RUNTIME_SA" roles/datastore.user
# Builds run as their own account: since 2024, new projects build as the Compute Engine
# default account, which may lack these rights (or not exist at all).
for role in roles/logging.logWriter roles/artifactregistry.writer roles/storage.objectViewer; do
  bind_role "$BUILD_SA" "$role"
done

echo "==> Secrets"
SECRET_SPECS=()
for name in "${SECRET_VARS[@]}"; do
  if [[ -n "$(gcloud secrets versions list "$name" --filter="state=ENABLED" --limit=1 --format="value(name)" 2>/dev/null)" ]]; then
    gcloud secrets add-iam-policy-binding "$name" \
      --member="serviceAccount:$RUNTIME_SA" --role="roles/secretmanager.secretAccessor" >/dev/null
    SECRET_SPECS+=("$name=$name:latest")
    echo "    $name: mounted"
  else
    echo "    $name: not set, skipped"
  fi
done

ENV_FILE="$(mktemp)"
POLICY_FILE="$(mktemp)"
trap 'rm -f "$ENV_FILE" "$POLICY_FILE"' EXIT
echo 'PYTHONUNBUFFERED: "1"' > "$ENV_FILE"
for name in "${RUNTIME_VARS[@]}"; do
  value="${!name:-}"
  if [[ -n "$value" ]]; then
    value="${value//\\/\\\\}"
    value="${value//\"/\\\"}"
    printf '%s: "%s"\n' "$name" "$value" >> "$ENV_FILE"
  fi
done

echo "==> Deploying $FUNCTION_NAME ($PYTHON_RUNTIME, $REGION)"
deploy_args=(
  functions deploy "$FUNCTION_NAME" --gen2 --region="$REGION" --runtime="$PYTHON_RUNTIME"
  --source="$ROOT" --entry-point=reconcile --trigger-http --no-allow-unauthenticated
  --service-account="$RUNTIME_SA" --memory=512Mi --timeout=180s --max-instances=1
  --build-service-account="projects/$PROJECT_ID/serviceAccounts/$BUILD_SA"
  --env-vars-file="$ENV_FILE"
)
if ((${#SECRET_SPECS[@]})); then
  deploy_args+=(--set-secrets="$(IFS=,; echo "${SECRET_SPECS[*]}")")
else
  deploy_args+=(--clear-secrets)
fi
gcloud "${deploy_args[@]}"

echo "==> Image cleanup"
# Every deploy stores a new image in gcf-artifacts; only 0.5 GB per billing account is free.
cat > "$POLICY_FILE" <<'JSON'
[{"name": "keep-newest", "action": {"type": "Keep"}, "mostRecentVersions": {"keepCount": 2}},
 {"name": "delete-old", "action": {"type": "Delete"}, "condition": {"tagState": "any", "olderThan": "7d"}}]
JSON
if gcloud artifacts repositories set-cleanup-policies gcf-artifacts --location="$REGION" \
  --policy="$POLICY_FILE" --no-dry-run >/dev/null 2>&1; then
  echo "    gcf-artifacts: keeps the 2 newest images, deletes older ones after 7 days"
else
  echo "    warning: could not set the gcf-artifacts cleanup policy (optional)" >&2
fi

URL="$(gcloud functions describe "$FUNCTION_NAME" --region="$REGION" --format='value(serviceConfig.uri)')"
gcloud functions add-invoker-policy-binding "$FUNCTION_NAME" --region="$REGION" \
  --member="serviceAccount:$SCHEDULER_SA" >/dev/null

echo "==> Scheduler jobs"
upsert_job() {
  local name="$1" schedule="$2" uri="$3" verb=create
  if gcloud scheduler jobs describe "$name" --location="$REGION" >/dev/null 2>&1; then
    verb=update
  fi
  gcloud scheduler jobs "$verb" http "$name" --location="$REGION" --schedule="$schedule" \
    --time-zone="$SCHEDULER_TIME_ZONE" --uri="$uri" --http-method=POST \
    --oidc-service-account-email="$SCHEDULER_SA" --oidc-token-audience="$URL" \
    --attempt-deadline=180s >/dev/null
  echo "    $name: $schedule ($SCHEDULER_TIME_ZONE)"
}
upsert_job hydroqc-reconcile "$RECONCILE_SCHEDULE" "$URL"
upsert_job hydroqc-keepalive "$KEEPALIVE_SCHEDULE" "$URL?task=keepalive"

cat <<EOF

Deployed with DRY_RUN=${DRY_RUN:-true}.
Run it once now:
  gcloud scheduler jobs run hydroqc-reconcile --location=$REGION --project=$PROJECT_ID
Read the logs:
  gcloud functions logs read $FUNCTION_NAME --gen2 --region=$REGION --project=$PROJECT_ID --limit=20
Kill switch (pause everything):
  gcloud scheduler jobs pause hydroqc-reconcile --location=$REGION --project=$PROJECT_ID
EOF
