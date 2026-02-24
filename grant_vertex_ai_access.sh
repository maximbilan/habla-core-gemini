#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Grant Vertex AI invoke permission to a Cloud Run service runtime account.

Usage:
  ./grant_vertex_ai_access.sh -p <project_id> [-r <region>] [-s <service_name>] [--skip-verify]

Options:
  -p, --project       GCP project ID (required)
  -r, --region        Cloud Run region (default: us-central1)
  -s, --service       Cloud Run service name (default: habla-core-gemini)
      --skip-verify   Skip IAM binding verification query
  -h, --help          Show this help message
EOF
}

PROJECT_ID=""
REGION="us-central1"
SERVICE_NAME="habla-core-gemini"
SKIP_VERIFY="false"

while [[ $# -gt 0 ]]; do
  case "$1" in
    -p|--project)
      PROJECT_ID="${2:-}"
      shift 2
      ;;
    -r|--region)
      REGION="${2:-}"
      shift 2
      ;;
    -s|--service)
      SERVICE_NAME="${2:-}"
      shift 2
      ;;
    --skip-verify)
      SKIP_VERIFY="true"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      usage
      exit 1
      ;;
  esac
done

if [[ -z "$PROJECT_ID" ]]; then
  echo "Error: --project is required." >&2
  usage
  exit 1
fi

if ! command -v gcloud >/dev/null 2>&1; then
  echo "Error: gcloud is not installed or not on PATH." >&2
  exit 1
fi

echo "Using project: ${PROJECT_ID}"
echo "Using region: ${REGION}"
echo "Using service: ${SERVICE_NAME}"

gcloud config set project "$PROJECT_ID" >/dev/null

RUNTIME_SA="$(gcloud run services describe "$SERVICE_NAME" \
  --region "$REGION" \
  --format='value(spec.template.spec.serviceAccountName)' 2>/dev/null || true)"

if [[ -z "$RUNTIME_SA" ]]; then
  PROJECT_NUMBER="$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')"
  RUNTIME_SA="${PROJECT_NUMBER}-compute@developer.gserviceaccount.com"
  echo "No explicit Cloud Run service account found. Falling back to default compute SA."
fi

echo "Runtime service account: ${RUNTIME_SA}"

gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="serviceAccount:${RUNTIME_SA}" \
  --role="roles/aiplatform.user" >/dev/null

echo "Granted roles/aiplatform.user to ${RUNTIME_SA}."

if [[ "$SKIP_VERIFY" == "false" ]]; then
  echo "Verifying binding..."
  gcloud projects get-iam-policy "$PROJECT_ID" \
    --flatten="bindings[].members" \
    --filter="bindings.role:roles/aiplatform.user AND bindings.members:serviceAccount:${RUNTIME_SA}" \
    --format="table(bindings.role,bindings.members)"
fi

echo "Done."
