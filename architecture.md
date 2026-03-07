# habla-core-gemini Architecture

## 1. Scope

`habla-core-gemini` is a Gemini-based backend that provides:

- live phone-call translation (audio-first)
- outbound agent-mode calling
- caller-ID verification with per-device ownership

## 2. System Context

```mermaid
flowchart LR
    iOS[iOS Client] <-- REST + WS --> API[FastAPI app.main]
    API <-- Voice + Media Streams --> Twilio[(Twilio)]
    API <-- Live + Text Models --> Gemini[(Google Gemini)]
    API <-- Ownership API --> Accounts[habla-accounts]
```

## 3. Runtime Components

- `app/main.py`: HTTP + WebSocket routing and webhook handling
- `app/call_manager.py`: in-memory translation call state
- `app/websocket_handler.py`: iOS translation websocket lifecycle
- `app/translation_call_bridge.py`: bidirectional translation bridge
- `app/gemini_client.py`: Gemini live stream wrapper + reconnect behavior
- `app/agent_manager.py`: agent call orchestration
- `app/agent_gemini_session.py`: agent Gemini session handling
- `app/agent_transcript.py`: transcript store + optional translation-to-English
- `app/critical_info.py`: critical fact detection + confirmation prompts
- `app/caller_id_router.py`: caller-ID endpoints
- `app/caller_id_ownership_client.py`: ownership service integration
- `app/twilio_client.py`: Twilio call + TwiML helpers
- `app/request_auth.py`: request and websocket auth checks

## 4. Live Call Translation Design

### 4.1 Two-session topology

Each translation call runs two Gemini live sessions:

- Session A: iOS speaker -> callee language/audio
- Session B: callee speaker -> iOS language/audio

`TranslationCallBridge` coordinates both sessions concurrently.

### 4.2 Audio transport and conversion

```mermaid
sequenceDiagram
    participant iOS
    participant Core as habla-core-gemini
    participant GmA as Gemini Session A
    participant GmB as Gemini Session B
    participant Twilio

    iOS->>Core: WS /ws/{call_sid} PCM16@16k
    Core->>GmA: live audio input
    GmA-->>Core: translated audio output
    Core->>Twilio: mulaw@8k media payload

    Twilio-->>Core: /twilio/media-stream/{call_sid} mulaw@8k
    Core->>GmB: PCM16@16k input
    GmB-->>Core: translated audio output
    Core-->>iOS: PCM16@16k
```

### 4.3 Low-latency behavior

Translation mode is intentionally audio-first:

- binary audio on iOS translation WebSocket path
- bounded queues with drop-oldest policy under backpressure
- no dependency on transcript events for translation call UX

## 5. Translation Call Lifecycle

1. `POST /call` validates input and creates Twilio outbound call.
2. `CallManager.create_call` stores in-memory `CallState`.
3. iOS opens `WS /ws/{call_sid}` and session A starts.
4. Twilio calls webhook and opens `WS /twilio/media-stream/{call_sid}`; session B starts.
5. Audio flows bidirectionally until hangup/disconnect.
6. `cleanup_call` closes sessions/sockets and keeps an ended snapshot for status lookups.

`CallManager` keeps:

- `_active_calls`: active state
- `_ended_calls`: terminal snapshots after cleanup

## 6. Gemini Resilience

`GeminiLiveBridge` includes:

- reconnect attempts (`MAX_GEMINI_RECONNECT_ATTEMPTS`)
- linear reconnect backoff (`GEMINI_RECONNECT_BACKOFF_SECONDS * attempt`)
- graceful close handling
- bounded ingress queue (`AUDIO_QUEUE_MAX_CHUNKS`)

When overloaded, oldest audio chunks are dropped to preserve recency.

## 7. Agent Mode Architecture

Agent mode is isolated from translation mode:

- `AgentCallManager` owns Twilio + Gemini + iOS control channel per call
- supports dynamic instruction injection and explicit end controls
- emits `status`, `agent_status`, `transcript`, `transcript_update`, and fact signals to iOS
- uses `TranscriptService` and `CriticalInfoTracker`
- handles interruption by clearing pending Twilio outbound audio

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
    Manager->>Gemini: ensure session

    Twilio->>API: media payload (mulaw 8k)
    API->>Manager: handle_twilio_media(payload)
    Manager->>Gemini: send_audio(pcm 16k)
    Gemini-->>Manager: audio + transcript + status events
    Manager-->>Twilio: agent audio (mulaw 8k)

    iOS->>API: WS /agent/ws/{call_sid}
    iOS->>API: instruction / end_conversation / end_call
    API->>Manager: inject_instruction(...) / end_call()
    Manager->>Transcript: add entry + translate_to_english()
    Manager->>FactTracker: observe_text() / observe_translation_pair()
    Manager-->>iOS: status + agent_status + transcript + transcript_update + confirmations + verified summary
```

## 8. Caller-ID Ownership Model

Caller-ID routes enforce per-device access:

- verify/start and verify/status claim SID ownership
- list returns only SIDs claimed by device
- delete requires ownership and removes claim

Source of truth for ownership is `habla-accounts`.

## 9. Security Model

### 9.1 iOS route auth

If `HABLA_SECRET` is set:

- iOS REST + websocket routes require `Authorization`
- token is HMAC SHA-256 over `HABLA_APP_BUNDLE_ID`
- raw token and `Bearer <token>` formats are accepted

### 9.2 Device-scoped operations

Caller-ID operations require `X-Habla-Device-ID`.

### 9.3 Twilio callback trust boundary

Twilio callback endpoints are intentionally left outside Habla header auth.
Twilio request-signature validation is not currently enforced in `app/main.py`.

## 10. Deployment Architecture (Cloud Run)

Primary deployment path:

- `deploy.sh` for manual deployment
- `.github/workflows/deploy-main.yml` for CI deployment from `main`

Deployment model:

- GitHub OIDC + Workload Identity Federation
- Cloud Build -> Cloud Run
- runtime env vars + optional secret bindings

## 11. Operational Constraints

- Call state is in memory; process restarts end active call registries.
- Horizontal scaling requires sticky routing/session affinity to avoid call-state splits.
- Twilio media websocket for a call must land on the instance that owns that call state.
