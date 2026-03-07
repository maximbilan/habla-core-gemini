# habla-core-gemini

Gemini Live backend for Habla.

This service keeps the same iOS contracts as `habla-core`, while using Gemini Live for model audio generation/translation.

System architecture and sequence diagrams: [`architecture.md`](architecture.md)  
Direct Agent Mode flow diagram: [`architecture.md#71-agent-mode-runtime-sequence`](architecture.md#71-agent-mode-runtime-sequence).

## Current Implementation Summary

### Live Call Mode (fast audio-first path)

- Full-duplex phone-call translation using two Gemini sessions per call.
- Binary audio streaming only on iOS translation websocket path:
  - iOS PCM16 mono 16 kHz -> backend
  - backend PCM16 mono 16 kHz -> iOS
- Call mode is intentionally optimized for low latency and does not run agent-only extraction logic.

### Agent Mode

- Autonomous outbound agent call flow.
- WebSocket event stream includes:
  - `status`
  - `agent_status`
  - `transcript`
  - `transcript_update`
  - `critical_confirmation`
  - `verified_facts_summary`
- Handles interruption/barge-in behavior in agent session processing.

### Caller ID Isolation

- Caller ID verification/list/delete endpoints backed by Twilio outgoing caller IDs.
- Ownership is isolated per device with `X-Habla-Device-ID`.
- Ownership storage uses `habla-accounts` through `HABLA_ACCOUNTS_*` settings.

## API Surface

### Translation

- `GET /translation/languages`
- `POST /call`
- `POST /call/{sid}/end`
- `GET /call/{sid}/status`
- `WS /ws/{call_sid}`
- `POST /twilio/webhook/{call_sid}`
- `WS /twilio/media-stream/{call_sid}`
- `POST /twilio/status/{call_sid}`

### Agent

- `POST /agent/call`
- `POST /agent/call/{call_sid}/end`
- `GET /agent/call/{call_sid}/status`
- `POST /agent/twilio/webhook/{call_sid}`
- `WS /agent/ws/{call_sid}`
- `WS /agent/twilio/media-stream/{call_sid}`

### Caller ID

- `POST /caller-id/verify/start`
- `GET /caller-id/verify/status/{phone_number}`
- `GET /caller-id/list`
- `DELETE /caller-id/{sid}`

## Request Authentication

If `HABLA_SECRET` is set, iOS-facing REST + WS routes require:

- `Authorization: HMAC_SHA256(HABLA_SECRET, HABLA_APP_BUNDLE_ID)`

Caller ID ownership-sensitive routes also require:

- `X-Habla-Device-ID`

## Supported Languages

- `en-US`, `en-GB`, `en-AU`, `en-IN`
- `es-US`, `fr-FR`, `de-DE`, `it-IT`, `pt-BR`, `hi-IN`

## Local Development

### 1) Install

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2) Configure

```bash
cp .env.example .env
```

Choose one Gemini auth mode:

- AI Studio: `GOOGLE_GENAI_USE_VERTEXAI=FALSE` + `GOOGLE_API_KEY`
- Vertex AI: `GOOGLE_GENAI_USE_VERTEXAI=TRUE` + `GOOGLE_CLOUD_PROJECT` + `GOOGLE_CLOUD_LOCATION`

Also configure:

- Twilio (`TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` or API key pair, `TWILIO_FROM_NUMBER`)
- `PUBLIC_URL` reachable by Twilio
- optional iOS auth (`HABLA_SECRET`, `HABLA_APP_BUNDLE_ID`)
- caller-id ownership service (`HABLA_ACCOUNTS_BASE_URL`, `HABLA_ACCOUNTS_SERVICE_TOKEN`)

### 3) Run

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8080 --reload
```

## Tests

```bash
python -m compileall app
PYTHONPATH=. pytest -q
ruff check app tests
vulture --config pyproject.toml
```

## Deployment (Cloud Run)

### Manual

```bash
./deploy.sh
```

### CI/CD

`.github/workflows/deploy-main.yml` deploys on `main` using GitHub OIDC + Workload Identity Federation.

It forwards runtime vars/secrets for Gemini, Twilio, iOS auth, and `habla-accounts` integration.

## Repository Layout

```text
app/
  main.py
  config.py
  models.py
  call_manager.py
  translation_call_bridge.py
  websocket_handler.py
  gemini_client.py
  audio_utils.py
  language_support.py
  request_auth.py
  twilio_client.py
  caller_id_router.py
  caller_id_ownership_client.py
  agent_manager.py
  agent_gemini_session.py
  agent_prompts.py
  agent_transcript.py
  critical_info.py
  extraction_patterns.py
```
