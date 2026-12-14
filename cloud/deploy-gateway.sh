#!/usr/bin/env bash
# Deploy only the API key gateway. The API keeps its IAM check.
set -euo pipefail
: "${PROJECT_ID:?}" "${1:?published image commit SHA}"
name=keiba-collector-gateway
region=asia-northeast1
project_number=$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')
base="https://$name-$project_number.$region.run.app"
backend=$(gcloud run services describe keiba-collector-api --project="$PROJECT_ID" \
  --region="$region" --format='value(status.url)')
image="$region-docker.pkg.dev/$PROJECT_ID/keiba-collector/gateway:$1"
[[ "$backend" == https://keiba-collector-api-*.run.app ]]
gcloud run deploy "$name" --project="$PROJECT_ID" --region="$region" --image="$image" \
  --service-account="$name@$PROJECT_ID.iam.gserviceaccount.com" \
  --set-env-vars="GATEWAY_URL=$base,API_URL=$backend" \
  --set-secrets="/secrets/api-key=keiba-collector-api-key:${SECRET_VERSION:?provide the key version}" \
  --min=0 --max=1 --concurrency=4 --memory=512Mi --cpu=1 --timeout=180s \
  --no-invoker-iam-check --quiet
