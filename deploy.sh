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
SERVICE_NAME="${SERVICE_NAME:-habla-core-gemini}"
IMAGE_TAG="${IMAGE_TAG:-latest}"
IMAGE="gcr.io/${PROJECT_ID}/${SERVICE_NAME}:${IMAGE_TAG}"
PUBLIC_URL="${PUBLIC_URL:-}"
USE_VERTEX_AI="$(echo "${GOOGLE_GENAI_USE_VERTEXAI:-TRUE}" | tr '[:lower:]' '[:upper:]')"
USE_SECRET_MANAGER_SECRETS="$(echo "${USE_SECRET_MANAGER_SECRETS:-FALSE}" | tr '[:lower:]' '[:upper:]')"

MIN_INSTANCES="${MIN_INSTANCES:-1}"
TIMEOUT_SECONDS="${TIMEOUT_SECONDS:-3600}"
SESSION_AFFINITY="$(echo "${SESSION_AFFINITY:-TRUE}" | tr '[:lower:]' '[:upper:]')"
ALLOW_UNAUTHENTICATED="$(echo "${ALLOW_UNAUTHENTICATED:-TRUE}" | tr '[:lower:]' '[:upper:]')"

gcloud config set project "${PROJECT_ID}" >/dev/null

if [[ -z "${PUBLIC_URL}" ]]; then
  EXISTING_URL="$(gcloud run services describe "${SERVICE_NAME}" --region "${REGION}" --format='value(status.url)' 2>/dev/null || true)"
  if [[ -n "${EXISTING_URL}" ]]; then
    PUBLIC_URL="${EXISTING_URL}"
    echo "PUBLIC_URL not set; using current Cloud Run URL: ${PUBLIC_URL}"
  fi
fi

SET_ENV_VARS=""
SET_SECRETS=""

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

add_secret() {
  local key="$1"
  local secret_ref="$2"
  if [[ -z "${secret_ref}" ]]; then
    return
  fi
  if [[ -z "${SET_SECRETS}" ]]; then
    SET_SECRETS="${key}=${secret_ref}"
  else
    SET_SECRETS+=",${key}=${secret_ref}"
  fi
}

# Decide whether to prefer Secret Manager bindings for this env key.
prefer_secret_ref() {
  local secret_ref="$1"
  if [[ -z "${secret_ref}" ]]; then
    return 1
  fi
  if [[ "${USE_SECRET_MANAGER_SECRETS}" == "TRUE" ]]; then
    return 0
  fi
  # If a secret ref is provided explicitly, prefer it even when the global
  # switch is not set.
  return 0
}

add_env_var "GOOGLE_GENAI_USE_VERTEXAI" "${USE_VERTEX_AI}"
add_env_var "GOOGLE_CLOUD_PROJECT" "${PROJECT_ID}"
add_env_var "GOOGLE_CLOUD_LOCATION" "${REGION}"
add_env_var "GEMINI_MODEL" "${GEMINI_MODEL:-}"
add_env_var "GEMINI_VOICE_NAME" "${GEMINI_VOICE_NAME:-}"
add_env_var "GEMINI_VOICE_NAME_FEMALE" "${GEMINI_VOICE_NAME_FEMALE:-}"
add_env_var "GEMINI_VOICE_NAME_MALE" "${GEMINI_VOICE_NAME_MALE:-}"
add_env_var "AGENT_TEXT_MODEL" "${AGENT_TEXT_MODEL:-}"
add_env_var "DEFAULT_SOURCE_LANGUAGE" "${DEFAULT_SOURCE_LANGUAGE:-}"
add_env_var "DEFAULT_TARGET_LANGUAGE" "${DEFAULT_TARGET_LANGUAGE:-}"
add_env_var "IOS_AUDIO_SAMPLE_RATE" "${IOS_AUDIO_SAMPLE_RATE:-}"
add_env_var "GEMINI_AUDIO_SAMPLE_RATE" "${GEMINI_AUDIO_SAMPLE_RATE:-}"
add_env_var "MAX_GEMINI_RECONNECT_ATTEMPTS" "${MAX_GEMINI_RECONNECT_ATTEMPTS:-}"
add_env_var "GEMINI_RECONNECT_BACKOFF_SECONDS" "${GEMINI_RECONNECT_BACKOFF_SECONDS:-}"
add_env_var "AUDIO_QUEUE_MAX_CHUNKS" "${AUDIO_QUEUE_MAX_CHUNKS:-}"
add_env_var "ENABLE_TEXT_EVENTS" "${ENABLE_TEXT_EVENTS:-}"
add_env_var "AGENT_TRANSCRIPT_DEDUPE_SECONDS" "${AGENT_TRANSCRIPT_DEDUPE_SECONDS:-}"
add_env_var "AGENT_AUTO_END_DELAY_SECONDS" "${AGENT_AUTO_END_DELAY_SECONDS:-}"

if [[ "${USE_VERTEX_AI}" != "TRUE" ]]; then
  if prefer_secret_ref "${SECRET_GOOGLE_API_KEY:-}"; then
    add_secret "GOOGLE_API_KEY" "${SECRET_GOOGLE_API_KEY:-}"
  else
    add_env_var "GOOGLE_API_KEY" "${GOOGLE_API_KEY:-}"
  fi
fi

add_env_var "PUBLIC_URL" "${PUBLIC_URL}"
add_env_var "HABLA_APP_BUNDLE_ID" "${HABLA_APP_BUNDLE_ID:-}"
add_env_var "HABLA_ACCOUNTS_BASE_URL" "${HABLA_ACCOUNTS_BASE_URL:-}"
add_env_var "HABLA_ACCOUNTS_TIMEOUT_SECONDS" "${HABLA_ACCOUNTS_TIMEOUT_SECONDS:-}"
add_env_var "TWILIO_FROM_NUMBER" "${TWILIO_FROM_NUMBER:-}"

if prefer_secret_ref "${SECRET_HABLA_SECRET:-}"; then
  add_secret "HABLA_SECRET" "${SECRET_HABLA_SECRET:-}"
else
  add_env_var "HABLA_SECRET" "${HABLA_SECRET:-}"
fi

if prefer_secret_ref "${SECRET_HABLA_ACCOUNTS_SERVICE_TOKEN:-}"; then
  add_secret "HABLA_ACCOUNTS_SERVICE_TOKEN" "${SECRET_HABLA_ACCOUNTS_SERVICE_TOKEN:-}"
else
  add_env_var "HABLA_ACCOUNTS_SERVICE_TOKEN" "${HABLA_ACCOUNTS_SERVICE_TOKEN:-}"
fi

if prefer_secret_ref "${SECRET_TWILIO_ACCOUNT_SID:-}"; then
  add_secret "TWILIO_ACCOUNT_SID" "${SECRET_TWILIO_ACCOUNT_SID:-}"
else
  add_env_var "TWILIO_ACCOUNT_SID" "${TWILIO_ACCOUNT_SID:-}"
fi

if prefer_secret_ref "${SECRET_TWILIO_AUTH_TOKEN:-}"; then
  add_secret "TWILIO_AUTH_TOKEN" "${SECRET_TWILIO_AUTH_TOKEN:-}"
else
  add_env_var "TWILIO_AUTH_TOKEN" "${TWILIO_AUTH_TOKEN:-}"
fi

if [[ -n "${TWILIO_API_SID:-}" ]]; then
  API_SID_UPPER="$(printf '%s' "${TWILIO_API_SID}" | tr '[:lower:]' '[:upper:]')"
  if [[ "${API_SID_UPPER}" == SK* ]]; then
    add_env_var "TWILIO_API_SID" "${TWILIO_API_SID}"
    if prefer_secret_ref "${SECRET_TWILIO_API_SECRET:-}"; then
      add_secret "TWILIO_API_SECRET" "${SECRET_TWILIO_API_SECRET:-}"
    else
      add_env_var "TWILIO_API_SECRET" "${TWILIO_API_SECRET:-}"
    fi
  else
    echo "Skipping TWILIO_API_*: TWILIO_API_SID is not an SK-prefixed API key SID."
  fi
fi

printf 'Building image with Cloud Build...\n'
BUILD_SUBMIT_OUTPUT="$(
  gcloud builds submit \
    --tag "${IMAGE}" \
    --async \
    . 2>&1
)"
echo "${BUILD_SUBMIT_OUTPUT}"

BUILD_ID="$(
  printf '%s\n' "${BUILD_SUBMIT_OUTPUT}" \
    | sed -nE 's#.*builds/([0-9a-f-]+).*#\1#p' \
    | tail -n1
)"

if [[ -z "${BUILD_ID}" ]]; then
  BUILD_ID="$(gcloud builds list --filter="images:${IMAGE}" --sort-by="~createTime" --limit=1 --format='value(id)')"
fi

if [[ -z "${BUILD_ID}" ]]; then
  echo "Failed to obtain Cloud Build ID."
  exit 1
fi

echo "Cloud Build started: ${BUILD_ID}"
echo "Waiting for Cloud Build to finish..."
while true; do
  BUILD_STATUS="$(gcloud builds describe "${BUILD_ID}" --format='value(status)')"
  case "${BUILD_STATUS}" in
    SUCCESS)
      echo "Cloud Build succeeded."
      break
      ;;
    FAILURE|INTERNAL_ERROR|TIMEOUT|CANCELLED|EXPIRED)
      echo "Cloud Build failed with status: ${BUILD_STATUS}"
      gcloud builds describe "${BUILD_ID}" --format='yaml(id,status,logUrl)' || true
      exit 1
      ;;
    *)
      sleep 5
      ;;
  esac
done

printf 'Deploying to Cloud Run...\n'
DEPLOY_ARGS=(
  run deploy "${SERVICE_NAME}"
  --image "${IMAGE}"
  --region "${REGION}"
  --timeout "${TIMEOUT_SECONDS}"
  --min-instances "${MIN_INSTANCES}"
)

if [[ "${ALLOW_UNAUTHENTICATED}" == "TRUE" ]]; then
  DEPLOY_ARGS+=(--allow-unauthenticated)
fi

if [[ "${SESSION_AFFINITY}" == "TRUE" ]]; then
  DEPLOY_ARGS+=(--session-affinity)
fi

if [[ -n "${SET_ENV_VARS}" ]]; then
  DEPLOY_ARGS+=(--set-env-vars "${SET_ENV_VARS}")
fi

if [[ -n "${SET_SECRETS}" ]]; then
  DEPLOY_ARGS+=(--set-secrets "${SET_SECRETS}")
fi

gcloud "${DEPLOY_ARGS[@]}"

SERVICE_URL="$(gcloud run services describe "${SERVICE_NAME}" --region "${REGION}" --format 'value(status.url)')"
if [[ -z "${PUBLIC_URL}" && -n "${SERVICE_URL}" ]]; then
  echo "Setting PUBLIC_URL to deployed service URL: ${SERVICE_URL}"
  gcloud run services update "${SERVICE_NAME}" \
    --region "${REGION}" \
    --update-env-vars "PUBLIC_URL=${SERVICE_URL}" >/dev/null
fi

printf 'Service URL:\n'
gcloud run services describe "${SERVICE_NAME}" --region "${REGION}" --format 'value(status.url)'
