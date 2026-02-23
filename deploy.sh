#!/usr/bin/env bash
set -euo pipefail

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-habla-gemini}"
REGION="${GOOGLE_CLOUD_LOCATION:-us-central1}"
SERVICE_NAME="habla-core-gemini"
IMAGE="gcr.io/${PROJECT_ID}/${SERVICE_NAME}"
PUBLIC_URL="${PUBLIC_URL:-}"

SET_ENV_VARS="GOOGLE_CLOUD_PROJECT=${PROJECT_ID},GOOGLE_CLOUD_LOCATION=${REGION},GOOGLE_GENAI_USE_VERTEXAI=TRUE"

if [[ -n "${PUBLIC_URL}" ]]; then
  SET_ENV_VARS+=",PUBLIC_URL=${PUBLIC_URL}"
fi
if [[ -n "${HABLA_SECRET:-}" ]]; then
  SET_ENV_VARS+=",HABLA_SECRET=${HABLA_SECRET}"
fi
if [[ -n "${HABLA_APP_BUNDLE_ID:-}" ]]; then
  SET_ENV_VARS+=",HABLA_APP_BUNDLE_ID=${HABLA_APP_BUNDLE_ID}"
fi
if [[ -n "${TWILIO_ACCOUNT_SID:-}" ]]; then
  SET_ENV_VARS+=",TWILIO_ACCOUNT_SID=${TWILIO_ACCOUNT_SID}"
fi
if [[ -n "${TWILIO_AUTH_TOKEN:-}" ]]; then
  SET_ENV_VARS+=",TWILIO_AUTH_TOKEN=${TWILIO_AUTH_TOKEN}"
fi
if [[ -n "${TWILIO_FROM_NUMBER:-}" ]]; then
  SET_ENV_VARS+=",TWILIO_FROM_NUMBER=${TWILIO_FROM_NUMBER}"
fi
if [[ -n "${TWILIO_API_SID:-}" ]]; then
  SET_ENV_VARS+=",TWILIO_API_SID=${TWILIO_API_SID}"
fi
if [[ -n "${TWILIO_API_SECRET:-}" ]]; then
  SET_ENV_VARS+=",TWILIO_API_SECRET=${TWILIO_API_SECRET}"
fi

printf 'Building image with Cloud Build...\n'
gcloud builds submit --tag "${IMAGE}" .

printf 'Deploying to Cloud Run...\n'
gcloud run deploy "${SERVICE_NAME}" \
  --image "${IMAGE}" \
  --region "${REGION}" \
  --allow-unauthenticated \
  --session-affinity \
  --timeout 3600 \
  --min-instances 1 \
  --set-env-vars "${SET_ENV_VARS}"

printf 'Service URL:\n'
gcloud run services describe "${SERVICE_NAME}" --region "${REGION}" --format 'value(status.url)'
