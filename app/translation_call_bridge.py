"""Bidirectional iOS <-> Twilio translation bridge backed by Gemini Live."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Optional

from fastapi import WebSocket

from app.audio_utils import (
    decode_twilio_media,
    encode_twilio_media,
    mulaw_8k_to_pcm16_16k,
    pcm16_24k_to_mulaw_8k,
    resample_pcm16_mono,
)
from app.config import ENABLE_TEXT_EVENTS, GEMINI_AUDIO_SAMPLE_RATE, IOS_AUDIO_SAMPLE_RATE
from app.gemini_client import GeminiEvent, GeminiLiveBridge
from app.critical_info import CriticalInfoTracker

logger = logging.getLogger(__name__)

TEXT_EVENT_QUEUE_MAX_ITEMS = 128
TEXT_EVENT_QUEUE_TIMEOUT = 0.2


def _json_message(payload: dict[str, object]) -> str:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=True)


class TranslationCallBridge:
    """Owns two Gemini sessions for full-duplex phone-call translation."""

    def __init__(
        self,
        *,
        call_sid: str,
        source_language: str,
        target_language: str,
        voice_name: str,
    ) -> None:
        self.call_sid = call_sid
        self.source_language = source_language
        self.target_language = target_language
        self.voice_name = voice_name

        self.ios_ws: Optional[WebSocket] = None
        self.twilio_ws: Optional[WebSocket] = None
        self.twilio_stream_sid: Optional[str] = None

        self._a_source_to_target: GeminiLiveBridge | None = None
        self._b_target_to_source: GeminiLiveBridge | None = None
        self._tasks: list[asyncio.Task[None]] = []
        self._closed = False
        self._critical_tracker = CriticalInfoTracker()
        self._pending_source_text_a = ""
        self._pending_source_text_b = ""
        self._last_emitted_text_by_role: dict[str, str] = {}
        self._text_event_queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue(
            maxsize=TEXT_EVENT_QUEUE_MAX_ITEMS
        )

    async def start_session_a(self, ios_ws: WebSocket) -> None:
        """Start source->target session (iOS mic -> Twilio speaker)."""
        self.ios_ws = ios_ws
        if self._a_source_to_target is not None:
            return

        self._a_source_to_target = GeminiLiveBridge(
            call_sid=f"{self.call_sid}-a",
            source_language=self.source_language,
            target_language=self.target_language,
            voice_name=self.voice_name,
        )
        await self._a_source_to_target.start()
        self._tasks.append(asyncio.create_task(self._process_text_events()))
        self._tasks.append(asyncio.create_task(self._route_a_to_twilio()))
        logger.info(
            "[%s] Translation session A started (%s -> %s)",
            self.call_sid,
            self.source_language,
            self.target_language,
        )

    async def start_session_b(self, twilio_ws: WebSocket, stream_sid: str) -> None:
        """Start target->source session (Twilio mic -> iOS speaker)."""
        self.twilio_ws = twilio_ws
        self.twilio_stream_sid = stream_sid
        if self._b_target_to_source is not None:
            return

        self._b_target_to_source = GeminiLiveBridge(
            call_sid=f"{self.call_sid}-b",
            source_language=self.target_language,
            target_language=self.source_language,
            voice_name=self.voice_name,
        )
        await self._b_target_to_source.start()
        self._tasks.append(asyncio.create_task(self._route_b_to_ios()))
        logger.info(
            "[%s] Translation session B started (%s -> %s)",
            self.call_sid,
            self.target_language,
            self.source_language,
        )

    async def handle_ios_audio(self, pcm_16k: bytes) -> None:
        if self._a_source_to_target:
            await self._a_source_to_target.send_audio(pcm_16k)

    async def handle_twilio_media(self, payload_b64: str) -> None:
        if not self._b_target_to_source:
            return

        mulaw = decode_twilio_media(payload_b64)
        pcm_16k = mulaw_8k_to_pcm16_16k(mulaw)
        await self._b_target_to_source.send_audio(pcm_16k)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True

        for task in self._tasks:
            if not task.done():
                task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

        for bridge in (self._a_source_to_target, self._b_target_to_source):
            if bridge:
                try:
                    await bridge.close()
                except Exception:
                    pass

        while not self._text_event_queue.empty():
            role, text = self._text_event_queue.get_nowait()
            await self._handle_text_event(role=role, text=text)

        await self._emit_verified_summary()

    async def _route_a_to_twilio(self) -> None:
        bridge = self._a_source_to_target
        if not bridge:
            return

        try:
            async for event in bridge.events():
                if self._closed:
                    return
                await self._forward_a_event(event)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.error("[%s] route A->Twilio failed: %s", self.call_sid, exc)

    async def _route_b_to_ios(self) -> None:
        bridge = self._b_target_to_source
        if not bridge:
            return

        try:
            async for event in bridge.events():
                if self._closed:
                    return
                await self._forward_b_event(event)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.error("[%s] route B->iOS failed: %s", self.call_sid, exc)

    async def _forward_a_event(self, event: GeminiEvent) -> None:
        if event.kind == "audio" and event.audio:
            if not self.twilio_ws or not self.twilio_stream_sid:
                return

            payload = encode_twilio_media(pcm16_24k_to_mulaw_8k(event.audio))
            message = _json_message(
                {
                    "event": "media",
                    "streamSid": self.twilio_stream_sid,
                    "media": {"payload": payload},
                }
            )
            try:
                await self.twilio_ws.send_text(message)
            except Exception as exc:
                logger.warning("[%s] failed sending audio to Twilio: %s", self.call_sid, exc)
            return

        if event.kind == "interrupted":
            await self._send_twilio_clear()
            return

        if event.kind == "error" and event.detail:
            await self._send_ios_text(
                _json_message({"type": "error", "message": event.detail})
            )
            return

        if event.kind == "input_transcription" and event.text:
            self._enqueue_text_event("session_a_input", event.text)
            return

        if event.kind == "output_transcription" and event.text:
            self._enqueue_text_event("session_a_output", event.text)
            return

        if not ENABLE_TEXT_EVENTS:
            return

        if event.kind == "status" and event.detail:
            await self._send_ios_text(
                _json_message({"type": "status", "status": f"a:{event.detail}"})
            )

    async def _forward_b_event(self, event: GeminiEvent) -> None:
        if event.kind == "audio" and event.audio:
            if not self.ios_ws:
                return

            audio_bytes = event.audio
            if GEMINI_AUDIO_SAMPLE_RATE != IOS_AUDIO_SAMPLE_RATE:
                audio_bytes = resample_pcm16_mono(
                    audio_bytes,
                    from_rate=GEMINI_AUDIO_SAMPLE_RATE,
                    to_rate=IOS_AUDIO_SAMPLE_RATE,
                )
            try:
                await self.ios_ws.send_bytes(audio_bytes)
            except Exception as exc:
                logger.warning("[%s] failed sending translated audio to iOS: %s", self.call_sid, exc)
            return

        if event.kind == "interrupted":
            await self._send_ios_text(_json_message({"type": "interrupted"}))
            return

        if event.kind == "error" and event.detail:
            await self._send_ios_text(
                _json_message({"type": "error", "message": event.detail})
            )
            return

        if event.kind == "input_transcription" and event.text:
            self._enqueue_text_event("session_b_input", event.text)
            return

        if event.kind == "output_transcription" and event.text:
            self._enqueue_text_event("session_b_output", event.text)
            return

        if not ENABLE_TEXT_EVENTS:
            return

        if event.kind == "status" and event.detail:
            await self._send_ios_text(
                _json_message({"type": "status", "status": f"b:{event.detail}"})
            )

    async def _emit_critical_confirmations(self, prompts) -> None:
        for prompt in prompts:
            await self._send_ios_text(_json_message(prompt.to_payload()))

    async def _process_text_events(self) -> None:
        try:
            while not self._closed or not self._text_event_queue.empty():
                item = await self._read_text_event()
                if item is None:
                    continue
                role, text = item
                await self._handle_text_event(role=role, text=text)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.warning("[%s] text event worker failed: %s", self.call_sid, exc)

    async def _handle_text_event(self, *, role: str, text: str) -> None:
        if role == "session_a_input":
            self._pending_source_text_a = text
            return
        if role == "session_b_input":
            self._pending_source_text_b = text
            return

        candidate = self._coalesce_text(role=role, text=text)
        if not candidate:
            return

        await self._emit_critical_confirmations(
            self._critical_tracker.observe_text(role=role, text=candidate)
        )

        if role == "session_a_output":
            if self._pending_source_text_a:
                await self._emit_critical_confirmations(
                    self._critical_tracker.observe_translation_pair(
                        source_text=self._pending_source_text_a,
                        translated_text=candidate,
                    )
                )
                self._pending_source_text_a = ""
            if ENABLE_TEXT_EVENTS:
                await self._send_ios_text(
                    _json_message({"type": "translation", "text": candidate, "is_final": True})
                )
            return

        if role == "session_b_output":
            if self._pending_source_text_b:
                await self._emit_critical_confirmations(
                    self._critical_tracker.observe_translation_pair(
                        source_text=self._pending_source_text_b,
                        translated_text=candidate,
                    )
                )
                self._pending_source_text_b = ""
            if ENABLE_TEXT_EVENTS:
                await self._send_ios_text(
                    _json_message({"type": "transcription", "text": candidate, "is_final": True})
                )
            return

    async def _read_text_event(self) -> tuple[str, str] | None:
        try:
            return await asyncio.wait_for(self._text_event_queue.get(), timeout=TEXT_EVENT_QUEUE_TIMEOUT)
        except asyncio.TimeoutError:
            return None

    def _enqueue_text_event(self, role: str, text: str) -> None:
        cleaned = " ".join((text or "").split()).strip()
        if not cleaned:
            return
        try:
            self._text_event_queue.put_nowait((role, cleaned))
        except asyncio.QueueFull:
            try:
                _ = self._text_event_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                self._text_event_queue.put_nowait((role, cleaned))
            except asyncio.QueueFull:
                pass

    def _coalesce_text(self, *, role: str, text: str) -> str | None:
        cleaned = " ".join((text or "").split()).strip()
        if not cleaned:
            return None

        previous = self._last_emitted_text_by_role.get(role, "")
        if cleaned == previous:
            return None

        if previous and cleaned.startswith(previous):
            growth = len(cleaned) - len(previous)
            if growth < 12 and not cleaned.endswith((".", "!", "?")):
                return None

        self._last_emitted_text_by_role[role] = cleaned
        return cleaned

    async def _emit_verified_summary(self) -> None:
        summary = self._critical_tracker.summary_payload()
        facts = summary.get("facts", [])
        if not facts:
            return
        await self._send_ios_text(_json_message(summary))

    async def _send_twilio_clear(self) -> None:
        if not self.twilio_ws or not self.twilio_stream_sid:
            return
        message = _json_message({"event": "clear", "streamSid": self.twilio_stream_sid})
        try:
            await self.twilio_ws.send_text(message)
        except Exception:
            pass

    async def _send_ios_text(self, message: str) -> None:
        if not self.ios_ws:
            return
        try:
            await self.ios_ws.send_text(message)
        except Exception:
            pass
