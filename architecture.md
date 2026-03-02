# habla-core-gemini Architecture

## 1. Scope

`habla-core-gemini` is the Gemini-based backend for Habla with parity endpoints for:

- Live call translation (audio-first)
- Agent mode orchestration
- Caller-ID verification and device-scoped ownership

## 2. System Context

```mermaid
flowchart LR
    iOS[iOS Client] <-- REST + WS --> API[FastAPI app.main]
    API <-- Twilio Voice + Media Streams --> Twilio[(Twilio)]
    API <-- Gemini Live --> Gemini[(Google Gemini Live)]
    API <-- Ownership API --> Accounts[habla-accounts]
```

## 3. Process Components

- `app/main.py`: REST + websocket routing
- `app/call_manager.py`: translation call active/ended state
- `app/websocket_handler.py`: iOS translation websocket lifecycle
- `app/translation_call_bridge.py`: two-session translation bridge
- `app/gemini_client.py`: resilient Gemini live bridge + reconnect
- `app/agent_manager.py`: agent lifecycle/orchestration
- `app/agent_gemini_session.py`: agent-mode Gemini session wrapper
- `app/caller_id_router.py` + `app/caller_id_ownership_client.py`
- `app/request_auth.py`

## 4. Live Call Translation Design

### 4.1 Two-session topology

For each translation call:

- Session A: iOS source speech -> callee target speech
- Session B: Twilio callee speech -> iOS source speech

`TranslationCallBridge` manages both simultaneously.

### 4.2 Transport and conversion path

```mermaid
sequenceDiagram
    participant iOS
    participant Core as habla-core-gemini
    participant GmA as Gemini Session A
    participant GmB as Gemini Session B
    participant Twilio

    iOS->>Core: WS /ws/{call_sid} PCM16@16k
    Core->>GmA: realtime audio input
    GmA-->>Core: audio output
    Core->>Twilio: mulaw@8k media payload

    Twilio-->>Core: /twilio/media-stream/{call_sid} mulaw@8k
    Core->>GmB: PCM16@16k input
    GmB-->>Core: audio output
    Core-->>iOS: PCM16@16k
```

### 4.3 Low-latency mode behavior

Translation call mode is intentionally audio-first:

- Binary audio in/out on iOS translation WS path
- No dependency on text transcription events for call mode UX
- Bounded output queues with drop-oldest policy to cap lag

## 5. Translation Lifecycle

1. `POST /call` validates language/gender and initiates Twilio outbound call.
2. `CallManager.create_call` allocates in-memory `CallState`.
3. iOS connects `WS /ws/{call_sid}`; bridge starts session A.
4. Twilio hits webhook and opens `WS /twilio/media-stream/{call_sid}`; bridge starts session B.
5. Bidirectional audio continues until disconnect/hangup.
6. `cleanup_call` closes sessions/sockets and stores ended snapshot.

`CallManager` keeps:

- `_active_calls`: live state
- `_ended_calls`: recent terminal snapshots for status lookups after cleanup

## 6. Gemini Live Resilience

`GeminiLiveBridge` includes reconnect logic:

- max reconnect attempts (`MAX_GEMINI_RECONNECT_ATTEMPTS`)
- linear backoff (`GEMINI_RECONNECT_BACKOFF_SECONDS * attempt`)
- graceful close handling for API close codes
- bounded audio ingress queue (`AUDIO_QUEUE_MAX_CHUNKS`)

Under backpressure, oldest audio chunks are dropped to preserve recency/latency.

## 7. Agent Mode Architecture

Agent mode is a separate subsystem:

- `AgentCallManager` orchestrates Twilio + Gemini session + iOS control channel
- supports injected instructions and explicit end-conversation command
- emits transcript stream and quality/safety signals to iOS
- integrates `CriticalInfoTracker` for confirmations and verified facts summary
- handles interruption by sending Twilio `clear` event to flush pending outbound audio

### 7.1 Agent Mode Runtime Sequence

```mermaid
sequenceDiagram
    participant iOS as iOS Client
    participant API as FastAPI (app.main)
    participant Twilio as Twilio Voice + Media Streams
    participant Manager as AgentCallManager
    participant Gemini as AgentGeminiSession (Gemini Live)
    participant Transcript as TranscriptService
    participant FactTracker as CriticalInfoTracker

    iOS->>API: POST /agent/call
    API->>Twilio: create outbound call
    API->>Manager: agent_calls.create(call_sid, config)

    Twilio->>API: POST /agent/twilio/webhook/{call_sid}
    API-->>Twilio: TwiML Connect/Stream
    Twilio->>API: WS /agent/twilio/media-stream/{call_sid}
    API->>Manager: on_twilio_start(stream_sid)
    Manager->>Gemini: _ensure_gemini_session()

    Twilio->>API: media payload (mulaw 8k)
    API->>Manager: handle_twilio_media(payload)
    Manager->>Gemini: send_audio(pcm 16k)
    Gemini-->>Manager: audio + transcript + status events
    Manager-->>Twilio: agent audio (mulaw 8k)

    iOS->>API: WS /agent/ws/{call_sid}
    iOS->>API: instruction / end_conversation / end_call
    API->>Manager: inject_instruction(...) / end_call()
    Manager->>Transcript: add entry + async translate_to_english()
    Manager->>FactTracker: observe_text() / observe_translation_pair()
    Manager-->>iOS: status + agent_status + transcript + confirmations + verified summary
```

## 8. Caller-ID Ownership Model

Caller-ID routes enforce per-device isolation:

- verify/start and verify/status claim SID for device
- list filters caller-ids by claimed SID set
- delete requires ownership and removes claim record

Ownership source of truth is `habla-accounts`.

## 9. Security Model

### 9.1 iOS auth

If `HABLA_SECRET` is set:

- iOS REST + websocket routes require `Authorization`
- expected token: `HMAC_SHA256(HABLA_SECRET, HABLA_APP_BUNDLE_ID)`

### 9.2 Device-scoped operations

Caller-id routes require `X-Habla-Device-ID` for ownership checks.

## 10. Deployment Architecture (Cloud Run)

Primary deployment path:

- `deploy.sh` for manual deployment
- `.github/workflows/deploy-main.yml` for CI deploy on `main`

CI uses:

- GitHub OIDC + Workload Identity Federation
- Cloud Build / Cloud Run deployment
- runtime env + Secret Manager bindings

Process state is in-memory; cold restarts terminate active call registries.

## 11. Operational Considerations

- Stateless horizontal scaling is constrained by in-memory call ownership.
- Twilio media websocket for a call must reach the instance holding that call state.
- Live-call performance mostly depends on model turn latency; queue bounds prevent runaway buffering.
