"""Bidirectional iOS <-> Twilio translation bridge backed by Gemini Live."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import logging
import time
from typing import Optional

from fastapi import WebSocket

from app.audio_utils import (
    decode_twilio_media,
    encode_twilio_media,
    mulaw_8k_to_pcm16_16k,
    pcm16_24k_to_mulaw_8k,
    resample_pcm16_mono,
)
from app.config import GEMINI_AUDIO_SAMPLE_RATE, IOS_AUDIO_SAMPLE_RATE
from app.gemini_client import GeminiEvent, GeminiLiveBridge

logger = logging.getLogger(__name__)
AUDIO_OUTPUT_QUEUE_MAX_CHUNKS = 48


def _json_message(payload: dict[str, object]) -> str:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=True)


@dataclass(slots=True)
class _LatencyTrace:
    trace_id: int
    direction: str
    ingress_recv_monotonic: float
    model_send_monotonic: float


@dataclass(slots=True)
class _QueuedAudio:
    audio: bytes
    queued_monotonic: float
    trace: _LatencyTrace | None = None
    first_output_monotonic: float | None = None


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
        self._twilio_output_queue: asyncio.Queue[_QueuedAudio] = asyncio.Queue(
            maxsize=AUDIO_OUTPUT_QUEUE_MAX_CHUNKS
        )
        self._ios_output_queue: asyncio.Queue[_QueuedAudio] = asyncio.Queue(
            maxsize=AUDIO_OUTPUT_QUEUE_MAX_CHUNKS
        )
        self._trace_seq_a = 0
        self._trace_seq_b = 0
        self._active_trace_a: _LatencyTrace | None = None
        self._active_trace_b: _LatencyTrace | None = None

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
        self._tasks.append(asyncio.create_task(self._route_a_to_twilio()))
        self._tasks.append(asyncio.create_task(self._send_twilio_output()))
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
        self._tasks.append(asyncio.create_task(self._send_ios_output()))
        logger.info(
            "[%s] Translation session B started (%s -> %s)",
            self.call_sid,
            self.target_language,
            self.source_language,
        )

    async def handle_ios_audio(self, pcm_16k: bytes) -> None:
        if self._a_source_to_target:
            now = time.monotonic()
            if self._active_trace_a is None:
                self._trace_seq_a += 1
                self._active_trace_a = _LatencyTrace(
                    trace_id=self._trace_seq_a,
                    direction="ios_to_twilio",
                    ingress_recv_monotonic=now,
                    model_send_monotonic=now,
                )
                logger.debug(
                    "[%s] latency trace=%d dir=%s ingress_to_model_send_ms=0.0",
                    self.call_sid,
                    self._active_trace_a.trace_id,
                    self._active_trace_a.direction,
                )
            await self._a_source_to_target.send_audio(pcm_16k)

    async def handle_twilio_media(self, payload_b64: str) -> None:
        if not self._b_target_to_source:
            return

        mulaw = decode_twilio_media(payload_b64)
        pcm_16k = mulaw_8k_to_pcm16_16k(mulaw)
        now = time.monotonic()
        if self._active_trace_b is None:
            self._trace_seq_b += 1
            self._active_trace_b = _LatencyTrace(
                trace_id=self._trace_seq_b,
                direction="twilio_to_ios",
                ingress_recv_monotonic=now,
                model_send_monotonic=now,
            )
            logger.debug(
                "[%s] latency trace=%d dir=%s ingress_to_model_send_ms=0.0",
                self.call_sid,
                self._active_trace_b.trace_id,
                self._active_trace_b.direction,
            )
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

            now = time.monotonic()
            trace = self._active_trace_a
            first_output_monotonic: float | None = None
            if trace is not None:
                first_output_monotonic = now
                self._log_first_model_audio(trace, first_output_monotonic)
                self._active_trace_a = None
            self._enqueue_output_audio(
                self._twilio_output_queue,
                _QueuedAudio(
                    audio=event.audio,
                    queued_monotonic=now,
                    trace=trace,
                    first_output_monotonic=first_output_monotonic,
                ),
            )
            return

        if event.kind == "interrupted":
            # Keep buffered Twilio playback to avoid audible clipping when callers overlap.
            self._active_trace_a = None
            return

        if event.kind == "error" and event.detail:
            logger.warning("[%s] Gemini session A error: %s", self.call_sid, event.detail)

    async def _forward_b_event(self, event: GeminiEvent) -> None:
        if event.kind == "audio" and event.audio:
            if not self.ios_ws:
                return

            now = time.monotonic()
            trace = self._active_trace_b
            first_output_monotonic: float | None = None
            if trace is not None:
                first_output_monotonic = now
                self._log_first_model_audio(trace, first_output_monotonic)
                self._active_trace_b = None
            self._enqueue_output_audio(
                self._ios_output_queue,
                _QueuedAudio(
                    audio=event.audio,
                    queued_monotonic=now,
                    trace=trace,
                    first_output_monotonic=first_output_monotonic,
                ),
            )
            return

        if event.kind == "interrupted":
            self._active_trace_b = None
            return

        if event.kind == "error" and event.detail:
            logger.warning("[%s] Gemini session B error: %s", self.call_sid, event.detail)

    async def _send_twilio_output(self) -> None:
        try:
            while not self._closed:
                queued = await self._read_output_chunk(self._twilio_output_queue)
                if queued is None:
                    continue
                if not self.twilio_ws or not self.twilio_stream_sid:
                    continue

                payload = encode_twilio_media(pcm16_24k_to_mulaw_8k(queued.audio))
                message = _json_message(
                    {
                        "event": "media",
                        "streamSid": self.twilio_stream_sid,
                        "media": {"payload": payload},
                    }
                )
                try:
                    await self.twilio_ws.send_text(message)
                    self._log_ws_send_latency(
                        queued=queued,
                        sink="twilio",
                        ws_send_monotonic=time.monotonic(),
                    )
                except Exception as exc:
                    logger.warning("[%s] failed sending audio to Twilio: %s", self.call_sid, exc)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.error("[%s] Twilio sender failed: %s", self.call_sid, exc)

    async def _send_ios_output(self) -> None:
        try:
            while not self._closed:
                queued = await self._read_output_chunk(self._ios_output_queue)
                if queued is None:
                    continue
                if not self.ios_ws:
                    continue

                audio_bytes = queued.audio
                if GEMINI_AUDIO_SAMPLE_RATE != IOS_AUDIO_SAMPLE_RATE:
                    audio_bytes = resample_pcm16_mono(
                        audio_bytes,
                        from_rate=GEMINI_AUDIO_SAMPLE_RATE,
                        to_rate=IOS_AUDIO_SAMPLE_RATE,
                    )
                try:
                    await self.ios_ws.send_bytes(audio_bytes)
                    self._log_ws_send_latency(
                        queued=queued,
                        sink="ios",
                        ws_send_monotonic=time.monotonic(),
                    )
                except Exception as exc:
                    logger.warning("[%s] failed sending translated audio to iOS: %s", self.call_sid, exc)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.error("[%s] iOS sender failed: %s", self.call_sid, exc)

    async def _read_output_chunk(self, queue: asyncio.Queue[_QueuedAudio]) -> _QueuedAudio | None:
        try:
            return await asyncio.wait_for(queue.get(), timeout=0.2)
        except asyncio.TimeoutError:
            return None

    def _enqueue_output_audio(self, queue: asyncio.Queue[_QueuedAudio], chunk: _QueuedAudio) -> None:
        try:
            queue.put_nowait(chunk)
        except asyncio.QueueFull:
            try:
                _ = queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                queue.put_nowait(chunk)
            except asyncio.QueueFull:
                pass

    def _log_first_model_audio(self, trace: _LatencyTrace, first_output_monotonic: float) -> None:
        logger.info(
            "[%s] latency dir=%s trace=%d ingress_to_model_send_ms=%.1f model_to_first_audio_ms=%.1f ingress_to_first_audio_ms=%.1f",
            self.call_sid,
            trace.direction,
            trace.trace_id,
            (trace.model_send_monotonic - trace.ingress_recv_monotonic) * 1000.0,
            (first_output_monotonic - trace.model_send_monotonic) * 1000.0,
            (first_output_monotonic - trace.ingress_recv_monotonic) * 1000.0,
        )

    def _log_ws_send_latency(
        self,
        *,
        queued: _QueuedAudio,
        sink: str,
        ws_send_monotonic: float,
    ) -> None:
        queue_to_ws_send_ms = (ws_send_monotonic - queued.queued_monotonic) * 1000.0
        if queued.trace is None or queued.first_output_monotonic is None:
            logger.debug(
                "[%s] latency sink=%s queue_to_ws_send_ms=%.1f",
                self.call_sid,
                sink,
                queue_to_ws_send_ms,
            )
            return

        logger.info(
            "[%s] latency dir=%s trace=%d first_audio_to_ws_send_ms=%.1f end_to_end_first_audio_ms=%.1f queue_to_ws_send_ms=%.1f sink=%s",
            self.call_sid,
            queued.trace.direction,
            queued.trace.trace_id,
            (ws_send_monotonic - queued.first_output_monotonic) * 1000.0,
            (ws_send_monotonic - queued.trace.ingress_recv_monotonic) * 1000.0,
            queue_to_ws_send_ms,
            sink,
        )
