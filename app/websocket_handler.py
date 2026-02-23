"""iOS websocket handler for translation-mode audio bridging."""

from __future__ import annotations

import asyncio
import json
import logging

from fastapi import WebSocket, WebSocketDisconnect

from app.audio_utils import resample_pcm16_mono
from app.call_manager import CallManager, CallStatus
from app.config import ENABLE_TEXT_EVENTS, GEMINI_AUDIO_SAMPLE_RATE, IOS_AUDIO_SAMPLE_RATE
from app.gemini_client import GeminiEvent, GeminiLiveBridge
from app.request_auth import require_authorized_websocket

logger = logging.getLogger(__name__)


def _json_message(payload: dict[str, object]) -> str:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=True)


async def handle_translation_websocket(ws: WebSocket, call_sid: str, call_manager: CallManager) -> None:
    require_authorized_websocket(ws)
    await ws.accept()

    state = call_manager.get_call(call_sid)
    if not state:
        await ws.close(code=4004, reason="Call not found")
        return

    call_manager.attach_ios_websocket(call_sid, ws)

    try:
        bridge = GeminiLiveBridge(
            call_sid=call_sid,
            source_language=state.source_language,
            target_language=state.target_language,
        )
        await bridge.start()
    except Exception as exc:
        logger.error("[%s] failed to start Gemini bridge: %s", call_sid, exc)
        await ws.send_text(_json_message({"type": "error", "message": str(exc)}))
        await ws.close(code=1011, reason="Gemini bridge init failed")
        await call_manager.cleanup_call(call_sid, status=CallStatus.FAILED)
        return

    call_manager.attach_bridge(call_sid, bridge)
    call_manager.set_status(call_sid, CallStatus.IN_PROGRESS)

    logger.info("[%s] iOS WebSocket connected", call_sid)

    ios_to_gemini_task = asyncio.create_task(_ios_to_gemini(ws, bridge))
    gemini_to_ios_task = asyncio.create_task(_gemini_to_ios(ws, bridge))

    ended_with_error = False

    try:
        done, pending = await asyncio.wait(
            {ios_to_gemini_task, gemini_to_ios_task},
            return_when=asyncio.FIRST_COMPLETED,
        )

        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

        for task in done:
            exc = task.exception()
            if exc is None:
                continue
            if isinstance(exc, WebSocketDisconnect):
                continue
            ended_with_error = True
            logger.error("[%s] translation websocket task error: %s", call_sid, exc)
    finally:
        status = CallStatus.FAILED if ended_with_error else CallStatus.COMPLETED
        await call_manager.cleanup_call(call_sid, status=status)
        logger.info("[%s] iOS WebSocket disconnected", call_sid)


async def _ios_to_gemini(ws: WebSocket, bridge: GeminiLiveBridge) -> None:
    while True:
        message = await ws.receive()

        if message.get("type") == "websocket.disconnect":
            raise WebSocketDisconnect(code=1000)

        audio_chunk = message.get("bytes")
        if isinstance(audio_chunk, (bytes, bytearray)) and audio_chunk:
            await bridge.send_audio(bytes(audio_chunk))
            continue

        text_payload = message.get("text")
        if text_payload:
            # Keep compatibility for potential future control messages.
            continue


async def _gemini_to_ios(ws: WebSocket, bridge: GeminiLiveBridge) -> None:
    async for event in bridge.events():
        await _forward_event_to_ios(ws, event)


async def _forward_event_to_ios(ws: WebSocket, event: GeminiEvent) -> None:
    if event.kind == "audio" and event.audio:
        audio_bytes = event.audio
        if GEMINI_AUDIO_SAMPLE_RATE != IOS_AUDIO_SAMPLE_RATE:
            audio_bytes = resample_pcm16_mono(
                audio_bytes,
                from_rate=GEMINI_AUDIO_SAMPLE_RATE,
                to_rate=IOS_AUDIO_SAMPLE_RATE,
            )
        await ws.send_bytes(audio_bytes)
        return

    if event.kind == "interrupted":
        await ws.send_text(_json_message({"type": "interrupted"}))
        return

    if event.kind == "input_transcription" and event.text and ENABLE_TEXT_EVENTS:
        await ws.send_text(
            _json_message(
                {
                    "type": "transcription",
                    "text": event.text,
                    "is_final": True,
                }
            )
        )
        return

    if event.kind == "output_transcription" and event.text and ENABLE_TEXT_EVENTS:
        await ws.send_text(
            _json_message(
                {
                    "type": "translation",
                    "text": event.text,
                    "is_final": True,
                }
            )
        )
        return

    if event.kind == "error" and event.detail:
        await ws.send_text(
            _json_message(
                {
                    "type": "error",
                    "message": event.detail,
                }
            )
        )
        return

    if event.kind == "status" and event.detail and ENABLE_TEXT_EVENTS:
        await ws.send_text(_json_message({"type": "status", "status": event.detail}))
