#!/usr/bin/env bash
set -euo pipefail
: "${PROJECT_ID:?}" "${1:?provide a published image tag (commit SHA)}"
region=asia-northeast1
name=keiba-collector
image="$region-docker.pkg.dev/$PROJECT_ID/$name/app:$1"
volume="name=data,type=cloud-storage,bucket=$PROJECT_ID-$name,mount-options=uid=65532;gid=65532"
common=(--project="$PROJECT_ID" --region="$region" --image="$image" --quiet
        --clear-volumes --clear-volume-mounts
        --add-volume-mount=volume=data,mount-path=/data)
jobs=(history weekly entry odds live)
if [[ "${LIVE_ONLY:-0}" == 1 ]]; then jobs=(live); fi
for job in "${jobs[@]}"; do
  args=""
  env_vars="DATA_DIR=/data"
  case "$job" in
    history) timeout=72h; args=--previous-month ;;
    weekly) timeout=4h ;;
    live) timeout=9h; env_vars+=",LIVE_BUCKET=$PROJECT_ID-$name" ;;
    *) timeout=10m ;;
  esac
  if [[ "$job" != live ]]; then env_vars+=",BATCH_BUCKET=$PROJECT_ID-$name"; fi
  gcloud run jobs deploy "$name-$job" "${common[@]}" \
    --service-account="$name-job@$PROJECT_ID.iam.gserviceaccount.com" \
    --set-env-vars="$env_vars" --add-volume="$volume" --command="python,-m,keiba_collector,$job" \
    --args="$args" --tasks=1 --parallelism=1 --task-timeout="$timeout" --max-retries=0 --memory=2Gi --cpu=1
done

if [[ "${JOBS_ONLY:-0}" == 1 || "${LIVE_ONLY:-0}" == 1 ]]; then
  exit 0
fi
gcloud run deploy "$name-api" "${common[@]}" \
  --service-account="$name-api@$PROJECT_ID.iam.gserviceaccount.com" \
  --set-env-vars="DATA_DIR=/data,STATS_BUCKET=$PROJECT_ID-$name" --add-volume="$volume,readonly=true" --args=api --execution-environment=gen2 \
  --no-allow-unauthenticated --invoker-iam-check --min=0 --max=2 --memory=512Mi
