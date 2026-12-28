#!/usr/bin/env bash
set -euo pipefail
: "${PROJECT_ID:?}" "${1:?provide a published image tag (commit SHA)}"
region=asia-northeast1
name=keiba-collector
image="$region-docker.pkg.dev/$PROJECT_ID/$name/app:$1"
volume="name=data,type=cloud-storage,bucket=$PROJECT_ID-$name,mount-options=uid=65532;gid=65532"
common=(--project="$PROJECT_ID" --region="$region" --image="$image" --quiet
        --clear-volumes --clear-volume-mounts
        "--add-volume-mount=volume=data,mount-path=/data")
read -r -a jobs <<< "${COLLECTOR_JOBS:-history weekly live}"
if [[ "${LIVE_ONLY:-0}" == 1 ]]; then jobs=(live); fi

# Validate the whole selection before changing any job.
if [[ ${#jobs[@]} == 0 ]]; then echo "Empty job selection" >&2; exit 2; fi
for job in "${jobs[@]}"; do
  case "$job" in
    history|weekly|entry|odds) ;;
    live)
      if [[ -n "${LIVE_CONFIG_SECRET:-}" && ! "$LIVE_CONFIG_SECRET" =~ ^[a-zA-Z0-9_-]+:[1-9][0-9]*$ ]]; then
        echo "Set LIVE_CONFIG_SECRET to a Secret Manager name:version." >&2
        exit 2
      fi ;;
    *) echo "Unknown job: $job" >&2; exit 2 ;;
  esac
done

for job in "${jobs[@]}"; do
  args=""
  extra=()
  env_vars="DATA_DIR=/data"
  case "$job" in
    history) timeout=72h; args=--previous-month ;;
    weekly) timeout=4h ;;
    live)
      # Runaway protection. Normal completion follows the last race.
      timeout=12h
      env_vars+=",LIVE_BUCKET=$PROJECT_ID-$name"
      if [[ -n "${LIVE_CONFIG_SECRET:-}" ]]; then
        args=--config=/etc/keiba/config.toml
        extra=("--update-secrets=/etc/keiba/config.toml=$LIVE_CONFIG_SECRET")
      else
        extra=(--remove-secrets=/etc/keiba/config.toml)
      fi ;;
    *) timeout=10m ;;
  esac
  if [[ "$job" != live ]]; then env_vars+=",BATCH_BUCKET=$PROJECT_ID-$name"; fi
  gcloud run jobs deploy "$name-$job" "${common[@]}" \
    --service-account="$name-job@$PROJECT_ID.iam.gserviceaccount.com" \
    --set-env-vars="$env_vars" --add-volume="$volume" --command="python,-m,keiba_collector,$job" \
    --args="$args" "${extra[@]}" --tasks=1 --parallelism=1 --task-timeout="$timeout" --max-retries=0 --memory=2Gi --cpu=1
done

if [[ "${JOBS_ONLY:-0}" == 1 || "${LIVE_ONLY:-0}" == 1 ]]; then
  exit 0
fi
gcloud run deploy "$name-api" "${common[@]}" \
  --service-account="$name-api@$PROJECT_ID.iam.gserviceaccount.com" \
  --set-env-vars="DATA_DIR=/data,STATS_BUCKET=$PROJECT_ID-$name" --add-volume="$volume,readonly=true" --args=api --execution-environment=gen2 \
  --no-allow-unauthenticated --invoker-iam-check --min=0 --max=2 --memory=512Mi
