"""iOS websocket handler for translation-mode (Twilio-backed) call audio."""

from __future__ import annotations

import logging

from fastapi import WebSocket, WebSocketDisconnect

from app.call_manager import CallManager, CallStatus
from app.twilio_client import end_twilio_call
from app.request_auth import require_authorized_websocket

logger = logging.getLogger(__name__)


async def handle_translation_websocket(ws: WebSocket, call_sid: str, call_manager: CallManager) -> None:
    require_authorized_websocket(ws)
    await ws.accept()

    state = call_manager.get_call(call_sid)
    if not state or not state.bridge:
        await ws.close(code=4004, reason="Call not found")
        return

    call_manager.attach_ios_websocket(call_sid, ws)
    bridge = state.bridge

    try:
        await bridge.start_session_a(ws)
    except Exception as exc:
        logger.error("[%s] failed to start translation session A: %s", call_sid, exc)
        await ws.close(code=1011, reason="Translation session failed to start")
        await call_manager.cleanup_call(call_sid, status=CallStatus.FAILED)
        return

    call_manager.set_status(call_sid, CallStatus.IN_PROGRESS)
    logger.info("[%s] iOS WebSocket connected", call_sid)

    status = CallStatus.COMPLETED
    try:
        while True:
            message = await ws.receive()
            if message.get("type") == "websocket.disconnect":
                raise WebSocketDisconnect(code=1000)

            audio_chunk = message.get("bytes")
            if isinstance(audio_chunk, (bytes, bytearray)) and audio_chunk:
                await bridge.handle_ios_audio(bytes(audio_chunk))
                continue
    except WebSocketDisconnect:
        status = CallStatus.COMPLETED
    except Exception as exc:
        status = CallStatus.FAILED
        logger.error("[%s] iOS WebSocket error: %s", call_sid, exc)
    finally:
        # iOS leg ended: terminate PSTN leg and close all call resources.
        end_twilio_call(call_sid)
        await call_manager.cleanup_call(call_sid, status=status)
        logger.info("[%s] iOS WebSocket disconnected", call_sid)
