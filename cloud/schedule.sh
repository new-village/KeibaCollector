#!/usr/bin/env bash
# Run after deploying the Cloud Run jobs. Reapply to update the schedules.
set -euo pipefail
: "${PROJECT_ID:?}"
region=asia-northeast1
account="keiba-collector-scheduler@$PROJECT_ID.iam.gserviceaccount.com"
cloud() { gcloud --quiet --project="$PROJECT_ID" "$@"; }

if [[ "${LIVE_ONLY:-0}" == 1 ]]; then
  if [[ -z "${LIVE_CRON:-}" ]]; then echo "Set LIVE_CRON." >&2; exit 2; fi
elif [[ -z "${HISTORY_CRON:-}${ENTRIES_CRON:-}${WEEKLY_CRON:-}${LIVE_CRON:-}" ]]; then
  echo "Set a schedule, for example ENTRIES_CRON='0 18 * * *'." >&2
  exit 2
fi

if ! cloud iam service-accounts describe "$account" >/dev/null 2>&1; then
  cloud iam service-accounts create keiba-collector-scheduler \
    --display-name="KeibaCollector scheduled jobs"
fi

configure_schedule() {
  local job="keiba-collector-$1" cron="$2" action=create header=--headers
  # A newly created service account may not be visible to Cloud Run immediately.
  for delay in 2 4 8 16 32; do
    if cloud run jobs add-iam-policy-binding "$job" --region="$region" \
      --member="serviceAccount:$account" --role=roles/run.invoker >/dev/null; then
      break
    fi
    if [[ "$delay" == 32 ]]; then return 1; fi
    sleep "$delay"
  done
  if cloud scheduler jobs describe "$job" --location="$region" >/dev/null 2>&1; then
    action=update
    header=--update-headers
  fi
  cloud scheduler jobs "$action" http "$job" --location="$region" \
    --schedule="$cron" --time-zone=Asia/Tokyo --max-retry-attempts=0 \
    --uri="https://run.googleapis.com/v2/projects/$PROJECT_ID/locations/$region/jobs/$job:run" \
    --http-method=POST "$header=Content-Type=application/json" --message-body='{}' \
    --oauth-service-account-email="$account" --oauth-token-scope=https://www.googleapis.com/auth/cloud-platform
}

# Only update jobs for which the operator supplied a schedule.
if [[ "${LIVE_ONLY:-0}" != 1 ]]; then
  if [[ -n "${HISTORY_CRON:-}" ]]; then configure_schedule history "$HISTORY_CRON"; fi
  if [[ -n "${ENTRIES_CRON:-}" ]]; then configure_schedule entries "$ENTRIES_CRON"; fi
  if [[ -n "${WEEKLY_CRON:-}" ]]; then configure_schedule weekly "$WEEKLY_CRON"; fi
fi
if [[ -n "${LIVE_CRON:-}" ]]; then configure_schedule live "$LIVE_CRON"; fi
