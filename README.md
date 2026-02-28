# habla-core-gemini

New backend for Habla built from scratch for the Gemini Live Agent Challenge.

This service keeps the iOS translation-mode and agent-mode contracts while replacing model logic with Gemini Live native-audio sessions.

## Hackathon Alignment

- Category: **Live Agents**
- Model: **Gemini Live native-audio** (`GEMINI_MODEL`, Vertex default `gemini-live-2.5-flash-native-audio`)
- SDK: **google-genai Python SDK**
- Cloud target: **Google Cloud Run**
- Required UX behavior: **barge-in/interruption support**
- Language requirement: **English supported** (`en-US` default)

## Architecture

![Architecture](architecture.png)

```mermaid
flowchart LR
    A[iOS App\nPCM16 mono 16 kHz] <--> B[Cloud Run\nhabla-core-gemini\nFastAPI + WebSocket Bridge]
    B <--> C[Gemini Live API\nNative audio-in/audio-out]
    B --> D[Call/session state\nIn-memory lifecycle]
```

## iOS Compatibility Contract

The iOS translation flow in `../habla-ios` is preserved:

1. `POST /call` with:
   - `to`
   - `from` (optional)
   - `source_language`
   - `target_language`
   - `voice_gender` (optional: `female` or `male`)
2. Connect `WS /ws/{call_sid}`
3. Send binary audio frames (`PCM16`, mono, `16 kHz`)
4. Receive binary translated audio frames (`PCM16`, mono, resampled to `16 kHz`)

The backend also sends optional WS text events (ignored by current iOS translation client):

- `{"type":"transcription","text":"...","is_final":true}`
- `{"type":"translation","text":"...","is_final":true}`
- `{"type":"interrupted"}`
- `{"type":"error","message":"..."}`

The iOS **agent mode** flow is also implemented:

1. `POST /agent/call` with:
   - `to`
   - `from` (optional)
   - `prompt`
   - `user_name`
   - `language`
   - `voice_gender` (optional: `female` or `male`)
2. Connect `WS /agent/ws/{call_sid}`
3. Send control messages:
   - `{"type":"instruction","text":"..."}`
   - `{"type":"end_conversation","text":"..."}`
4. Receive events:
   - `{"type":"status","status":"ringing|connected|ended|failed"}`
   - `{"type":"agent_status","status":"listening|thinking|speaking"}`
   - `{"type":"transcript","role":"agent|callee","text_original":"...","text_en":null,"timestamp":"..."}`
   - `{"type":"transcript_update","role":"agent|callee","text_original":"...","text_en":"...","timestamp":"..."}`

Twilio callbacks used by agent mode:

- `POST /agent/twilio/webhook/{call_sid}`
- `WS /agent/twilio/media-stream/{call_sid}`

Caller-ID UI compatibility endpoints are also available:

- `POST /caller-id/verify/start`
- `GET /caller-id/verify/status/{phone_number}`
- `GET /caller-id/list`
- `DELETE /caller-id/{sid}`

These caller-ID endpoints are backed by Twilio outgoing caller-ID verification.

## Local Development

### 1) Install dependencies

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2) Configure environment

```bash
cp .env.example .env
```

Pick one auth mode:

- Google AI Studio: set `GOOGLE_GENAI_USE_VERTEXAI=FALSE` and `GOOGLE_API_KEY`
- Vertex AI: set `GOOGLE_GENAI_USE_VERTEXAI=TRUE`, `GOOGLE_CLOUD_PROJECT`, `GOOGLE_CLOUD_LOCATION`

For agent mode, set Twilio env vars from `.env.example` (`TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM_NUMBER`, `PUBLIC_URL`).
For caller-id ownership isolation, also set `HABLA_ACCOUNTS_BASE_URL` and `HABLA_ACCOUNTS_SERVICE_TOKEN`.

### 3) Run server

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8080 --reload
```

Health check:

```bash
curl http://localhost:8080/
```

## Cloud Run Deployment

### Option A: one-command script

```bash
./deploy.sh
```

`deploy.sh` auto-loads variables from local `.env` (if present) and forwards runtime settings to Cloud Run, including `GEMINI_MODEL`.
It now also supports secure Secret Manager bindings via `--set-secrets` when you provide `SECRET_*` refs (for example `SECRET_HABLA_SECRET=habla-secret:latest`).

### Option B: Cloud Build

```bash
gcloud builds submit --config cloudbuild.yaml .
```

## Main Branch CI Deployment (Secure)

This repo includes `.github/workflows/deploy-main.yml`:

- Runs `./deploy.sh` on every push to `main` (including merge commits)
- Can also be triggered manually with `workflow_dispatch`
- Uses GitHub OIDC + Google Workload Identity Federation (no static JSON key)

### 1) GitHub Secrets (required)

- `GCP_WORKLOAD_IDENTITY_PROVIDER`
  Example: `projects/123456789/locations/global/workloadIdentityPools/github/providers/github`
- `GCP_SERVICE_ACCOUNT`
  Example: `github-actions-deployer@<project>.iam.gserviceaccount.com`

### 2) GitHub Repository Variables (required)

- `GOOGLE_CLOUD_PROJECT`
- `GOOGLE_CLOUD_LOCATION` (for example `us-central1`)
- `GOOGLE_GENAI_USE_VERTEXAI` (`TRUE` recommended)
- `GEMINI_MODEL` (for example `gemini-live-2.5-flash-native-audio`)
- `TWILIO_FROM_NUMBER`
- `TWILIO_ACCOUNT_SID` (or set `SECRET_TWILIO_ACCOUNT_SID` instead)
- `HABLA_APP_BUNDLE_ID`
- `HABLA_ACCOUNTS_BASE_URL`

Optional runtime tuning vars supported by workflow:
- `GEMINI_VOICE_NAME`, `GEMINI_VOICE_NAME_FEMALE`, `GEMINI_VOICE_NAME_MALE`, `AGENT_TEXT_MODEL`
- `DEFAULT_SOURCE_LANGUAGE`, `DEFAULT_TARGET_LANGUAGE`
- `IOS_AUDIO_SAMPLE_RATE`, `GEMINI_AUDIO_SAMPLE_RATE`
- `MAX_GEMINI_RECONNECT_ATTEMPTS`, `GEMINI_RECONNECT_BACKOFF_SECONDS`
- `AUDIO_QUEUE_MAX_CHUNKS`, `ENABLE_TEXT_EVENTS`
- `AGENT_TRANSCRIPT_DEDUPE_SECONDS`, `AGENT_AUTO_END_DELAY_SECONDS`
- `HABLA_ACCOUNTS_TIMEOUT_SECONDS`
- `MIN_INSTANCES`, `TIMEOUT_SECONDS`, `SESSION_AFFINITY`, `ALLOW_UNAUTHENTICATED`

### 3) Secret Manager reference vars (recommended)

Set these as GitHub Repository Variables to secret references (not values):

- `SECRET_HABLA_SECRET` -> e.g. `habla-secret:latest`
- `SECRET_TWILIO_AUTH_TOKEN` -> e.g. `twilio-auth-token:latest`
- `SECRET_TWILIO_API_SECRET` -> e.g. `twilio-api-secret:latest` (if API key auth is used)
- `SECRET_GOOGLE_API_KEY` -> e.g. `google-api-key:latest` (only if `GOOGLE_GENAI_USE_VERTEXAI=FALSE`)
- `SECRET_TWILIO_ACCOUNT_SID` -> optional, if you also keep Account SID in Secret Manager
- `SECRET_HABLA_ACCOUNTS_SERVICE_TOKEN` -> e.g. `habla-accounts-service-token:latest`

The workflow sets `USE_SECRET_MANAGER_SECRETS=TRUE`, so `deploy.sh` will bind these via Cloud Run `--set-secrets`.

### 4) IAM required for deploy service account

Grant your GitHub deploy service account at least:

- `roles/run.admin`
- `roles/iam.serviceAccountUser` (on runtime service account used by Cloud Run)
- `roles/cloudbuild.builds.editor`
- `roles/artifactregistry.writer` (or equivalent container registry push role)
- `roles/secretmanager.secretAccessor` (for all bound runtime secrets)

## Barge-in / Interruption Handling

Gemini interruption signals are forwarded to iOS as:

```json
{"type":"interrupted"}
```

Current iOS translation-mode code ignores text WS frames, so binary audio compatibility is unchanged. To hard-stop playback buffers on interruption, the iOS client should handle this event by flushing scheduled audio.

## Repository Structure

```text
app/
  main.py               # FastAPI routes and app bootstrap
  config.py             # env settings
  request_auth.py       # REST/WS auth using Authorization header
  models.py             # pydantic request/response models
  caller_id_router.py   # caller-id compatibility endpoints for iOS
  twilio_client.py      # Twilio outbound calls + TwiML helpers
  language_support.py   # language validation + prompt builder
  audio_utils.py        # PCM16 resampling helpers
  call_manager.py       # in-memory call/session lifecycle
  gemini_client.py      # Gemini Live bidirectional bridge
  websocket_handler.py  # iOS WS orchestration
  agent_prompts.py      # agent system prompt templates
  agent_gemini_session.py # Gemini Live wrapper for agent mode
  agent_transcript.py   # transcript storage + EN translation
  agent_manager.py      # agent call registry and orchestration
Dockerfile
cloudbuild.yaml
deploy.sh
.env.example
```

## Third-Party Disclosure

- FastAPI (MIT)
- Uvicorn (BSD-style)
- google-genai (Google SDK license)
- audioop-lts (Python-compatible audio processing replacement)
- twilio (Twilio Python helper library)

Reference-only companion repos (not part of this submission codebase):
- `../habla-ios` (iOS test client)
- `../habla-core` (legacy backend protocol reference)
