#!/usr/bin/env bash
# Deploy only the OAuth gateway. The API keeps its IAM check.
set -euo pipefail
: "${PROJECT_ID:?}" "${GOOGLE_SUBJECT:?}" "${1:?published image commit SHA}"
name=keiba-collector-oauth
region=asia-northeast1
project_number=$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')
base="https://$name-$project_number.$region.run.app"
backend=$(gcloud run services describe keiba-collector-api --project="$PROJECT_ID" \
  --region="$region" --format='value(status.url)')
image="$region-docker.pkg.dev/$PROJECT_ID/keiba-collector/oauth:$1"
[[ "$GOOGLE_SUBJECT" =~ ^[0-9]+$ && "$backend" == https://keiba-collector-api-*.run.app ]]
gcloud run deploy "$name" --project="$PROJECT_ID" --region="$region" --image="$image" \
  --service-account="$name@$PROJECT_ID.iam.gserviceaccount.com" \
  --set-env-vars="GATEWAY_URL=$base,API_URL=$backend,GOOGLE_SUBJECT=$GOOGLE_SUBJECT" \
  --set-secrets="/secrets/client.json=$name:${SECRET_VERSION:-1}" \
  --execution-environment=gen2 --clear-volumes --clear-volume-mounts \
  --add-volume="name=state,type=cloud-storage,bucket=$PROJECT_ID-$name,mount-options=uid=65532;gid=65532;metadata-cache-ttl-secs=0" \
  --add-volume-mount=volume=state,mount-path=/state \
  --min=0 --max=1 --concurrency=1 --memory=512Mi --cpu=1 --timeout=180s \
  --no-invoker-iam-check --quiet
