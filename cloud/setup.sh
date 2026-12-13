#!/usr/bin/env bash
# One-time provisioning in a project with the required APIs enabled.
set -euo pipefail
: "${PROJECT_ID:?}" "${GITHUB_REPOSITORY:?}" "${REPOSITORY_ID:?}"
[[ "$GITHUB_REPOSITORY" =~ ^[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+$ && "$REPOSITORY_ID" =~ ^[0-9]+$ ]] || exit 2
region=asia-northeast1
name=keiba-collector
bucket="gs://$PROJECT_ID-$name"
cloud() { gcloud --project="$PROJECT_ID" --quiet "$@"; }
number=$(cloud projects describe "$PROJECT_ID" --format='value(projectNumber)')
cloud artifacts repositories create "$name" --repository-format=docker --location="$region"
cloud storage buckets create "$bucket" --location="$region" --uniform-bucket-level-access --public-access-prevention
for kind in job api; do
  sa="$name-$kind"
  cloud iam service-accounts create "$sa" --display-name="KeibaCollector $kind"
  role=roles/storage.objectViewer
  if [[ "$kind" == job ]]; then role=roles/storage.objectUser; fi
  for delay in 2 4 8 16 32; do
    if cloud storage buckets add-iam-policy-binding "$bucket" \
    --member="serviceAccount:$sa@$PROJECT_ID.iam.gserviceaccount.com" --role="$role" >/dev/null; then break; fi
    if [[ $delay == 32 ]]; then exit 1; fi
    sleep "$delay"
  done
done
cloud iam workload-identity-pools create "$name" --location=global
cloud iam workload-identity-pools providers create-oidc github --location=global \
  --workload-identity-pool="$name" --issuer-uri=https://token.actions.githubusercontent.com \
  --attribute-mapping="google.subject=assertion.sub,attribute.repository_id=assertion.repository_id" \
  --attribute-condition="assertion.repository_id=='$REPOSITORY_ID' && assertion.repository=='$GITHUB_REPOSITORY' && assertion.ref=='refs/heads/main' && assertion.workflow_ref=='$GITHUB_REPOSITORY/.github/workflows/image.yml@refs/heads/main' && assertion.event_name in ['push','workflow_dispatch']"
pool="projects/$number/locations/global/workloadIdentityPools/$name"
cloud artifacts repositories add-iam-policy-binding "$name" --location="$region" \
  --member="principalSet://iam.googleapis.com/$pool/attribute.repository_id/$REPOSITORY_ID" \
  --role=roles/artifactregistry.writer >/dev/null
echo "GitHub Actions variable GCP_TARGET=$PROJECT_ID:$number"
