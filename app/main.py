"""FastAPI entrypoint for habla-core-gemini."""

from __future__ import annotations

import json
import logging
from urllib.parse import parse_qs

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response

from app.agent_manager import AgentCallConfig, agent_calls
from app.call_manager import CallManager, CallStatus
from app.config import (
    DEFAULT_SOURCE_LANGUAGE,
    DEFAULT_TARGET_LANGUAGE,
    SERVER_HOST,
    SERVER_PORT,
    SERVICE_NAME,
)
from app.translation_call_bridge import TranslationCallBridge
from app.language_support import (
    default_translation_languages,
    normalize_voice_gender,
    resolve_voice_name,
    resolve_supported_language,
    resolve_translation_languages,
    supported_languages_payload,
)
from app.models import (
    AgentCallRequest,
    AgentCallResponse,
    CallRequest,
    CallResponse,
    CallStatusResponse,
    EndCallResponse,
    TranslationLanguageListResponse,
)
from app.goal_tracker import normalize_goal_required_fields
from app.caller_id_router import router as caller_id_router
from app.request_auth import (
    auth_enabled,
    optional_device_id,
    require_authorized_request,
    require_authorized_websocket,
)
from app.twilio_client import (
    end_twilio_call,
    fetch_twilio_call_status,
    generate_agent_media_stream_twiml,
    generate_translation_media_stream_twiml,
    initiate_agent_outbound_call,
    initiate_translation_outbound_call,
)
from app.websocket_handler import handle_translation_websocket

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)

app = FastAPI(
    title="Habla Core Gemini",
    description="Real-time speech-to-speech translation backend powered by Gemini Live API",
    version="0.1.0",
)
call_manager = CallManager()
app.include_router(
    caller_id_router,
    dependencies=[Depends(require_authorized_request)],
)

if auth_enabled():
    logger.info("Backend request auth enabled")
else:
    logger.warning("Backend request auth disabled (HABLA_SECRET is empty)")


def _extract_form_field_from_urlencoded_body(body: bytes, field_name: str) -> str | None:
    if not body:
        return None
    try:
        parsed = parse_qs(body.decode("utf-8"), keep_blank_values=True)
    except UnicodeDecodeError:
        return None
    values = parsed.get(field_name)
    if not values:
        return None
    return values[-1]


async def _extract_twilio_form_field(
    request: Request,
    field_name: str,
    fallback_value: str | None = None,
) -> str | None:
    content_type = (request.headers.get("content-type") or "").lower()
    if "application/x-www-form-urlencoded" in content_type:
        value = _extract_form_field_from_urlencoded_body(await request.body(), field_name)
        return value or fallback_value

    try:
        form = await request.form()
    except Exception:
        return fallback_value

    value = form.get(field_name)
    if value is None:
        return fallback_value
    return str(value)


async def _extract_twilio_call_sid(request: Request, fallback_call_sid: str) -> str:
    sid = await _extract_twilio_form_field(request, "CallSid", fallback_call_sid)
    return sid or fallback_call_sid


def _should_process_twilio_media_track(track: str | None) -> bool:
    if not track:
        return True
    normalized = track.strip().lower()
    return normalized not in {"outbound", "outbound_track"}


def _map_twilio_call_status_to_internal(status: str | None) -> CallStatus | None:
    if not status:
        return None

    normalized = status.strip().lower()
    if normalized in {"queued", "initiated", "ringing"}:
        return CallStatus.INITIATING
    if normalized in {"in-progress", "answered"}:
        return CallStatus.IN_PROGRESS
    if normalized in {"completed", "canceled"}:
        return CallStatus.COMPLETED
    if normalized in {"failed", "busy", "no-answer"}:
        return CallStatus.FAILED
    return None


def _normalize_goal_schema(req: AgentCallRequest) -> tuple[str, list[str]]:
    if not req.goal_schema:
        return "", []

    objective = (req.goal_schema.objective or "").strip() or (req.prompt or "").strip()
    required_fields = normalize_goal_required_fields(req.goal_schema.required_fields)
    return objective, required_fields


@app.get("/")
async def health() -> dict[str, str]:
    return {
        "service": SERVICE_NAME,
        "status": "running",
    }


@app.get(
    "/translation/languages",
    response_model=TranslationLanguageListResponse,
    dependencies=[Depends(require_authorized_request)],
)
async def translation_languages() -> TranslationLanguageListResponse:
    default_source, default_target = default_translation_languages()

    return TranslationLanguageListResponse(
        default_source_language=default_source,
        default_target_language=default_target,
        supported_languages=supported_languages_payload(),
    )


@app.post(
    "/call",
    response_model=CallResponse,
    dependencies=[Depends(require_authorized_request)],
)
async def create_call(
    req: CallRequest,
    device_id: str | None = Depends(optional_device_id),
) -> CallResponse:
    source_input = req.source_language or DEFAULT_SOURCE_LANGUAGE
    target_input = req.target_language or DEFAULT_TARGET_LANGUAGE

    try:
        source_language, target_language = resolve_translation_languages(
            source_input,
            target_input,
        )
        voice_gender = normalize_voice_gender(req.voice_gender)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    try:
        call_sid, caller_id = initiate_translation_outbound_call(
            req.to,
            req.from_,
            device_id=device_id,
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Failed to initiate outbound translation call: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    state = call_manager.create_call(
        call_sid=call_sid,
        to_number=req.to,
        from_number=caller_id,
        source_language=source_language,
        target_language=target_language,
    )
    state.bridge = TranslationCallBridge(
        call_sid=call_sid,
        source_language=source_language,
        target_language=target_language,
        voice_name=resolve_voice_name(voice_gender),
    )
    call_manager.attach_bridge(call_sid, state.bridge)

    return CallResponse(call_sid=call_sid, status=CallStatus.INITIATING.value)


@app.post(
    "/call/{call_sid}/end",
    response_model=EndCallResponse,
    dependencies=[Depends(require_authorized_request)],
)
async def end_call(call_sid: str) -> EndCallResponse:
    snapshot = call_manager.get_snapshot(call_sid)
    if not snapshot:
        raise HTTPException(status_code=404, detail="Call not found")

    end_twilio_call(call_sid)
    await call_manager.cleanup_call(call_sid, status=CallStatus.COMPLETED)
    return EndCallResponse(call_sid=call_sid, status=CallStatus.COMPLETED.value)


@app.get(
    "/call/{call_sid}/status",
    response_model=CallStatusResponse,
    dependencies=[Depends(require_authorized_request)],
)
async def call_status(call_sid: str) -> CallStatusResponse:
    snapshot = call_manager.get_snapshot(call_sid)
    if snapshot:
        return CallStatusResponse(
            call_sid=snapshot.call_sid,
            status=snapshot.status,
            to=snapshot.to_number,
            from_=snapshot.from_number,
            source_language=snapshot.source_language,
            target_language=snapshot.target_language,
        )

    twilio_fallback = fetch_twilio_call_status(call_sid)
    if twilio_fallback.get("status") == "unknown":
        raise HTTPException(status_code=404, detail="Call not found")

    default_source, default_target = default_translation_languages()
    return CallStatusResponse(
        call_sid=call_sid,
        status=twilio_fallback.get("status", "unknown"),
        to=twilio_fallback.get("to", ""),
        from_=twilio_fallback.get("from", ""),
        source_language=default_source,
        target_language=default_target,
    )


@app.websocket("/ws/{call_sid}")
async def ios_websocket(ws: WebSocket, call_sid: str) -> None:
    await handle_translation_websocket(ws, call_sid, call_manager)


@app.post("/twilio/webhook/{call_sid}")
async def twilio_webhook(call_sid: str, request: Request) -> Response:
    twilio_call_sid = await _extract_twilio_call_sid(request, call_sid)
    twiml = generate_translation_media_stream_twiml(twilio_call_sid)
    return Response(content=twiml, media_type="application/xml")


@app.websocket("/twilio/media-stream/{call_sid}")
async def twilio_media_stream(ws: WebSocket, call_sid: str) -> None:
    await ws.accept()

    stream_call_sid = call_sid
    state = call_manager.get_call(stream_call_sid)
    status = CallStatus.COMPLETED

    try:
        while True:
            data = json.loads(await ws.receive_text())
            event_type = data.get("event")

            if event_type == "start":
                stream_call_sid = data.get("start", {}).get("callSid", call_sid)
                state = call_manager.get_call(stream_call_sid) or state
                if not state or not state.bridge:
                    logger.error("[%s] No call state for translation Twilio stream", stream_call_sid)
                    status = CallStatus.FAILED
                    break

                stream_sid = data.get("start", {}).get("streamSid", "")
                call_manager.attach_twilio_websocket(stream_call_sid, ws, stream_sid)
                call_manager.set_status(stream_call_sid, CallStatus.IN_PROGRESS)
                await state.bridge.start_session_b(ws, stream_sid)
                logger.info(
                    "[%s] Translation Twilio stream started stream_sid=%s",
                    stream_call_sid,
                    stream_sid,
                )

            elif event_type == "media":
                if not state or not state.bridge:
                    continue

                media = data.get("media", {})
                track = media.get("track")
                if not _should_process_twilio_media_track(track):
                    continue

                payload = media.get("payload")
                if payload:
                    await state.bridge.handle_twilio_media(payload)

            elif event_type == "stop":
                logger.info("[%s] Translation Twilio stream stopped", stream_call_sid)
                break
    except WebSocketDisconnect:
        logger.info("[%s] Translation Twilio stream disconnected", stream_call_sid)
    except Exception as exc:
        status = CallStatus.FAILED
        logger.error("[%s] Translation Twilio stream error: %s", stream_call_sid, exc)
    finally:
        await call_manager.cleanup_call(stream_call_sid, status=status)


@app.post("/twilio/status/{call_sid}")
async def twilio_status_webhook(call_sid: str, request: Request) -> dict[str, str]:
    twilio_call_sid = await _extract_twilio_call_sid(request, call_sid)
    twilio_status = await _extract_twilio_form_field(request, "CallStatus", "") or ""

    mapped = _map_twilio_call_status_to_internal(twilio_status)
    if mapped is None:
        return {"ok": "true"}

    if mapped in {CallStatus.COMPLETED, CallStatus.FAILED}:
        logger.info("[%s] Twilio status callback terminal status=%s", twilio_call_sid, twilio_status)
        await call_manager.cleanup_call(twilio_call_sid, status=mapped)
    else:
        call_manager.set_status(twilio_call_sid, mapped)

    return {"ok": "true"}


@app.post(
    "/agent/call",
    response_model=AgentCallResponse,
    dependencies=[Depends(require_authorized_request)],
)
async def create_agent_call(
    req: AgentCallRequest,
    device_id: str | None = Depends(optional_device_id),
) -> AgentCallResponse:
    language = resolve_supported_language(req.language)
    if not language:
        raise HTTPException(status_code=422, detail=f"Unsupported language '{req.language}'")
    try:
        voice_gender = normalize_voice_gender(req.voice_gender)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    goal_objective, goal_required_fields = _normalize_goal_schema(req)

    call_sid, caller_id = initiate_agent_outbound_call(
        req.to,
        req.from_,
        device_id=device_id,
    )

    agent_calls.create(
        call_sid=call_sid,
        config=AgentCallConfig(
            to_number=req.to,
            from_number=caller_id,
            prompt=req.prompt,
            user_name=req.user_name,
            language=language.code,
            voice_name=resolve_voice_name(voice_gender),
            goal_objective=goal_objective,
            goal_required_fields=goal_required_fields,
        ),
    )

    return AgentCallResponse(call_sid=call_sid, status="initiating")


@app.post(
    "/agent/call/{call_sid}/end",
    dependencies=[Depends(require_authorized_request)],
)
async def end_agent_call(call_sid: str) -> dict[str, str]:
    manager = agent_calls.get(call_sid)
    if not manager:
        raise HTTPException(status_code=404, detail="Agent call not found")

    await manager.end_call()
    return {"status": "ended"}


@app.get(
    "/agent/call/{call_sid}/status",
    dependencies=[Depends(require_authorized_request)],
)
async def get_agent_call_status(call_sid: str) -> dict:
    manager = agent_calls.get(call_sid)
    if manager:
        return manager.status_payload()

    twilio_fallback = fetch_twilio_call_status(call_sid)
    return {
        "call_sid": call_sid,
        "status": twilio_fallback.get("status", "unknown"),
        "transcript": [],
    }


@app.post("/agent/twilio/webhook/{call_sid}")
async def agent_twilio_webhook(call_sid: str, request: Request) -> Response:
    twilio_call_sid = await _extract_twilio_call_sid(request, call_sid)
    twiml = generate_agent_media_stream_twiml(twilio_call_sid)
    return Response(content=twiml, media_type="application/xml")


@app.websocket("/agent/ws/{call_sid}")
async def agent_ios_websocket(ws: WebSocket, call_sid: str) -> None:
    require_authorized_websocket(ws)
    await ws.accept()

    manager = agent_calls.get(call_sid)
    if not manager:
        await ws.close(code=4004, reason="Agent call not found")
        return

    await manager.attach_ios_websocket(ws)

    try:
        while True:
            raw = await ws.receive_text()
            data = json.loads(raw)
            msg_type = data.get("type")

            if msg_type == "instruction":
                await manager.inject_instruction(str(data.get("text", "")))
            elif msg_type == "end_conversation":
                await manager.end_conversation(str(data.get("text", "")))
            elif msg_type == "end_call":
                await manager.end_call()
    except WebSocketDisconnect:
        manager.detach_ios_websocket(ws)
    except Exception as exc:
        logger.error("[%s] Agent iOS WS error: %s", call_sid, exc)
        manager.detach_ios_websocket(ws)


@app.websocket("/agent/twilio/media-stream/{call_sid}")
async def agent_twilio_media_stream(ws: WebSocket, call_sid: str) -> None:
    await ws.accept()
    manager = agent_calls.get(call_sid)
    stream_call_sid = call_sid

    try:
        while True:
            data = json.loads(await ws.receive_text())
            event_type = data.get("event")

            if event_type == "start":
                stream_call_sid = data.get("start", {}).get("callSid", call_sid)
                manager = agent_calls.get(stream_call_sid) or manager
                if not manager:
                    logger.error("No manager found for agent call %s", stream_call_sid)
                    break

                stream_sid = data.get("start", {}).get("streamSid", "")
                await manager.on_twilio_start(ws, stream_sid)

            elif event_type == "media" and manager:
                track = data.get("media", {}).get("track")
                if not _should_process_twilio_media_track(track):
                    continue

                payload = data.get("media", {}).get("payload")
                if payload:
                    await manager.handle_twilio_media(payload, track=track)

            elif event_type == "stop" and manager:
                await manager.end_call()
                break
    except WebSocketDisconnect:
        if manager:
            await manager.end_call()
    except Exception as exc:
        logger.error("[%s] Agent Twilio WS error: %s", stream_call_sid, exc)
        if manager:
            await manager.end_call()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=SERVER_HOST,
        port=SERVER_PORT,
        reload=True,
    )
