#!/usr/bin/env bash
set -euo pipefail
: "${PROJECT_ID:?}" "${1:?provide a published image tag (commit SHA)}"
region=asia-northeast1
name=keiba-analyzer
image="$region-docker.pkg.dev/$PROJECT_ID/$name/app:$1"
volume="name=data,type=cloud-storage,bucket=$PROJECT_ID-$name,mount-options=uid=65532;gid=65532"
common=(--project="$PROJECT_ID" --region="$region" --image="$image" --quiet
        --set-env-vars=DATA_DIR=/data --clear-volumes --clear-volume-mounts
        --add-volume-mount=volume=data,mount-path=/data)
gcloud run jobs deploy "$name" "${common[@]}" \
  --service-account="$name-job@$PROJECT_ID.iam.gserviceaccount.com" \
  --add-volume="$volume" --args=collect --tasks=1 --parallelism=1 \
  --task-timeout=24h --max-retries=0 --memory=2Gi --cpu=1
gcloud run deploy "$name-api" "${common[@]}" \
  --service-account="$name-api@$PROJECT_ID.iam.gserviceaccount.com" \
  --add-volume="$volume,readonly=true" --args=api --execution-environment=gen2 \
  --no-allow-unauthenticated --invoker-iam-check --min=0 --max=2 --memory=512Mi
