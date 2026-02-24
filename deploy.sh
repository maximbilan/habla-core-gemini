#!/usr/bin/env bash
set -euo pipefail

if [[ -f ".env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source ".env"
  set +a
fi

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-habla-gemini}"
REGION="${GOOGLE_CLOUD_LOCATION:-us-central1}"
SERVICE_NAME="habla-core-gemini"
IMAGE="gcr.io/${PROJECT_ID}/${SERVICE_NAME}"
PUBLIC_URL="${PUBLIC_URL:-}"
USE_VERTEX_AI="$(echo "${GOOGLE_GENAI_USE_VERTEXAI:-TRUE}" | tr '[:lower:]' '[:upper:]')"

gcloud config set project "${PROJECT_ID}" >/dev/null

if [[ -z "${PUBLIC_URL}" ]]; then
  EXISTING_URL="$(gcloud run services describe "${SERVICE_NAME}" --region "${REGION}" --format='value(status.url)' 2>/dev/null || true)"
  if [[ -n "${EXISTING_URL}" ]]; then
    PUBLIC_URL="${EXISTING_URL}"
    echo "PUBLIC_URL not set; using current Cloud Run URL: ${PUBLIC_URL}"
  fi
fi

SET_ENV_VARS=""

add_env_var() {
  local key="$1"
  local value="$2"
  if [[ -z "${value}" ]]; then
    return
  fi
  if [[ -z "${SET_ENV_VARS}" ]]; then
    SET_ENV_VARS="${key}=${value}"
  else
    SET_ENV_VARS+=",${key}=${value}"
  fi
}

add_env_var "GOOGLE_GENAI_USE_VERTEXAI" "${USE_VERTEX_AI}"
add_env_var "GOOGLE_CLOUD_PROJECT" "${PROJECT_ID}"
add_env_var "GOOGLE_CLOUD_LOCATION" "${REGION}"
add_env_var "GEMINI_MODEL" "${GEMINI_MODEL:-}"
add_env_var "GEMINI_VOICE_NAME" "${GEMINI_VOICE_NAME:-}"
add_env_var "AGENT_TEXT_MODEL" "${AGENT_TEXT_MODEL:-}"

if [[ "${USE_VERTEX_AI}" != "TRUE" ]]; then
  add_env_var "GOOGLE_API_KEY" "${GOOGLE_API_KEY:-}"
fi

add_env_var "PUBLIC_URL" "${PUBLIC_URL}"
add_env_var "HABLA_SECRET" "${HABLA_SECRET:-}"
add_env_var "HABLA_APP_BUNDLE_ID" "${HABLA_APP_BUNDLE_ID:-}"
add_env_var "TWILIO_ACCOUNT_SID" "${TWILIO_ACCOUNT_SID:-}"
add_env_var "TWILIO_AUTH_TOKEN" "${TWILIO_AUTH_TOKEN:-}"
add_env_var "TWILIO_FROM_NUMBER" "${TWILIO_FROM_NUMBER:-}"

if [[ -n "${TWILIO_API_SID:-}" && -n "${TWILIO_API_SECRET:-}" ]]; then
  API_SID_UPPER="$(printf '%s' "${TWILIO_API_SID}" | tr '[:lower:]' '[:upper:]')"
  if [[ "${API_SID_UPPER}" == SK* ]]; then
    add_env_var "TWILIO_API_SID" "${TWILIO_API_SID}"
    add_env_var "TWILIO_API_SECRET" "${TWILIO_API_SECRET}"
  else
    echo "Skipping TWILIO_API_*: TWILIO_API_SID is not an SK-prefixed API key SID."
  fi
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
