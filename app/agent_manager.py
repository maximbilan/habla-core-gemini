"""Agent Mode lifecycle manager and in-memory registry."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass

from fastapi import WebSocket

from app.agent_gemini_session import AgentGeminiSession
from app.agent_prompts import build_agent_prompt
from app.agent_transcript import TranscriptService
from app.audio_utils import (
    decode_twilio_media,
    encode_twilio_media,
    mulaw_8k_to_pcm16_16k,
    pcm16_24k_to_mulaw_8k,
    resample_pcm16_mono,
)
from app.config import (
    AGENT_AUTO_END_DELAY_SECONDS,
    AGENT_TRANSCRIPT_DEDUPE_SECONDS,
    DEFAULT_TARGET_LANGUAGE,
    GEMINI_AUDIO_SAMPLE_RATE,
)
from app.language_support import resolve_supported_language
from app.twilio_client import end_twilio_call

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class AgentCallConfig:
    to_number: str
    from_number: str | None
    prompt: str
    user_name: str
    language: str = DEFAULT_TARGET_LANGUAGE


class AgentCallManager:
    def __init__(self, call_sid: str, config: AgentCallConfig) -> None:
        self.call_sid = call_sid
        self.config = config

        language = resolve_supported_language(config.language)
        if not language:
            fallback = resolve_supported_language(DEFAULT_TARGET_LANGUAGE)
            if not fallback:
                raise ValueError("No valid default language configured")
            language = fallback
        self._callee_language = language

        self.status = "ringing"
        self.gemini_session: AgentGeminiSession | None = None
        self.ios_websocket: WebSocket | None = None
        self.twilio_websocket: WebSocket | None = None
        self.twilio_stream_sid: str | None = None
        self.transcript = TranscriptService(source_language_label=self._callee_language.label)

        self._status_lock = asyncio.Lock()
        self._end_lock = asyncio.Lock()
        self._gemini_start_lock = asyncio.Lock()
        self._ending = False
        self._opening_instruction_sent = False
        self._auto_end_task: asyncio.Task | None = None
        self._recent_transcript_emit_monotonic: dict[str, float] = {}

    def status_payload(self) -> dict:
        return {
            "call_sid": self.call_sid,
            "status": self.status,
            "transcript": [
                {
                    "role": entry.role,
                    "text_es": entry.text_es,
                    "text_en": entry.text_en,
                    "timestamp": entry.timestamp,
                }
                for entry in self.transcript.entries
            ],
        }

    async def attach_ios_websocket(self, ws: WebSocket) -> None:
        self.ios_websocket = ws
        await self._send_ios({"type": "status", "status": self.status})

        for entry in self.transcript.entries:
            await self._send_ios(
                {
                    "type": "transcript",
                    "role": entry.role,
                    "text_es": entry.text_es,
                    "text_en": entry.text_en,
                    "timestamp": entry.timestamp,
                }
            )

    def detach_ios_websocket(self, ws: WebSocket) -> None:
        if self.ios_websocket is ws:
            self.ios_websocket = None

    async def on_twilio_start(self, ws: WebSocket, stream_sid: str) -> None:
        self.twilio_websocket = ws
        self.twilio_stream_sid = stream_sid

        await self._set_status("connected")
        await self._ensure_gemini_session()

    async def handle_twilio_media(self, payload_b64: str, track: str | None = None) -> None:
        if self._ending:
            return

        if track and track.strip().lower() in {"outbound", "outbound_track"}:
            return

        await self._ensure_gemini_session()
        if not self.gemini_session:
            return

        mulaw = decode_twilio_media(payload_b64)
        pcm_16k = mulaw_8k_to_pcm16_16k(mulaw)
        await self.gemini_session.send_audio(pcm_16k)

    async def inject_instruction(self, instruction: str) -> None:
        text = (instruction or "").strip()
        if not text or self._ending:
            return

        await self._ensure_gemini_session()
        if not self.gemini_session:
            return

        await self.gemini_session.inject_instruction(
            f"[Additional instruction from caller]: {text}"
        )

    async def end_conversation(self, farewell_instruction: str) -> None:
        await self.inject_instruction(
            farewell_instruction or "Politely thank them, say goodbye, and end the call."
        )

        if self._auto_end_task and not self._auto_end_task.done():
            return

        async def _finish() -> None:
            await asyncio.sleep(AGENT_AUTO_END_DELAY_SECONDS)
            await self.end_call()

        self._auto_end_task = asyncio.create_task(_finish())

    async def end_call(self) -> None:
        async with self._end_lock:
            if self._ending:
                return
            self._ending = True

        if self._auto_end_task and not self._auto_end_task.done():
            self._auto_end_task.cancel()

        end_twilio_call(self.call_sid)

        if self.gemini_session:
            try:
                await self.gemini_session.stop()
            except Exception as exc:
                logger.warning("[%s] failed stopping Gemini session: %s", self.call_sid, exc)

        await self._set_status("ended")

    async def handle_gemini_audio(self, audio_data: bytes) -> None:
        if not self.twilio_websocket or not self.twilio_stream_sid:
            return

        pcm_24k = audio_data
        if GEMINI_AUDIO_SAMPLE_RATE != 24000:
            pcm_24k = resample_pcm16_mono(audio_data, from_rate=GEMINI_AUDIO_SAMPLE_RATE, to_rate=24000)

        mulaw = pcm16_24k_to_mulaw_8k(pcm_24k)
        payload = {
            "event": "media",
            "streamSid": self.twilio_stream_sid,
            "media": {
                "payload": encode_twilio_media(mulaw),
            },
        }

        try:
            await self.twilio_websocket.send_text(json.dumps(payload, separators=(",", ":")))
        except Exception as exc:
            logger.warning("[%s] failed sending media to Twilio: %s", self.call_sid, exc)

    async def handle_transcript(self, role: str, text: str, is_final: bool) -> None:
        cleaned = (text or "").strip()
        if not cleaned:
            return
        if not is_final:
            return
        if not self._should_emit_transcript(role, cleaned):
            return

        entry = self.transcript.add_entry(role, cleaned)
        await self._send_ios(
            {
                "type": "transcript",
                "role": role,
                "text_es": cleaned,
                "text_en": None,
                "timestamp": entry.timestamp,
            }
        )

        async def _translate_and_emit() -> None:
            translated = await self.transcript.translate_to_english(cleaned)
            entry.text_en = translated
            await self._send_ios(
                {
                    "type": "transcript_update",
                    "role": role,
                    "text_es": cleaned,
                    "text_en": translated,
                    "timestamp": entry.timestamp,
                }
            )

        asyncio.create_task(_translate_and_emit())

    async def handle_agent_status(self, status: str) -> None:
        await self._send_ios({"type": "agent_status", "status": status})

    async def handle_interrupted(self) -> None:
        if not self.twilio_websocket or not self.twilio_stream_sid:
            return

        clear_message = {
            "event": "clear",
            "streamSid": self.twilio_stream_sid,
        }
        try:
            await self.twilio_websocket.send_text(json.dumps(clear_message, separators=(",", ":")))
        except Exception as exc:
            logger.warning("[%s] failed sending Twilio clear: %s", self.call_sid, exc)

    async def handle_session_error(self, message: str) -> None:
        if self._ending:
            return

        self._ending = True
        if self._auto_end_task and not self._auto_end_task.done():
            self._auto_end_task.cancel()

        end_twilio_call(self.call_sid)
        await self._send_ios({"type": "error", "message": message})
        await self._set_status("failed")

    async def _ensure_gemini_session(self) -> None:
        if self.gemini_session and self.gemini_session.is_active:
            return

        async with self._gemini_start_lock:
            if self.gemini_session and self.gemini_session.is_active:
                return

            system_prompt = build_agent_prompt(
                user_prompt=self.config.prompt,
                user_name=self.config.user_name,
                callee_language_code=self._callee_language.code,
                callee_language_label=self._callee_language.label,
            )

            self.gemini_session = AgentGeminiSession(
                session_id=f"agent-{self.call_sid}",
                system_prompt=system_prompt,
                target_language_code=self._callee_language.code,
                on_audio_output=self.handle_gemini_audio,
                on_transcript=self.handle_transcript,
                on_agent_status=self.handle_agent_status,
                on_interrupted=self.handle_interrupted,
                on_session_error=self.handle_session_error,
            )
            await self.gemini_session.start()

            if not self._opening_instruction_sent:
                self._opening_instruction_sent = True
                await self.gemini_session.inject_instruction(
                    "[Additional instruction from caller]: "
                    "The call is now connected. Start with a brief greeting and the exact request from the caller."
                )

    async def _set_status(self, status: str) -> None:
        async with self._status_lock:
            if self.status == status:
                return
            self.status = status
        await self._send_ios({"type": "status", "status": status})

    async def _send_ios(self, payload: dict) -> None:
        if not self.ios_websocket:
            return
        try:
            await self.ios_websocket.send_json(payload)
        except Exception:
            self.ios_websocket = None

    def _should_emit_transcript(self, role: str, text: str) -> bool:
        normalized = self._normalize_transcript(text)
        if not normalized:
            return False

        key = f"{role}|{normalized}"
        now = asyncio.get_running_loop().time()
        cutoff = now - AGENT_TRANSCRIPT_DEDUPE_SECONDS

        self._recent_transcript_emit_monotonic = {
            existing_key: emitted_at
            for existing_key, emitted_at in self._recent_transcript_emit_monotonic.items()
            if emitted_at >= cutoff
        }

        previous = self._recent_transcript_emit_monotonic.get(key)
        if previous is not None and now - previous < AGENT_TRANSCRIPT_DEDUPE_SECONDS:
            return False

        self._recent_transcript_emit_monotonic[key] = now
        return True

    def _normalize_transcript(self, text: str) -> str:
        normalized = " ".join(text.strip().lower().split())
        normalized = re.sub(r"[^\w\s]", "", normalized)
        return normalized


class AgentCallRegistry:
    def __init__(self) -> None:
        self._calls: dict[str, AgentCallManager] = {}

    def create(self, call_sid: str, config: AgentCallConfig) -> AgentCallManager:
        manager = AgentCallManager(call_sid=call_sid, config=config)
        self._calls[call_sid] = manager
        return manager

    def get(self, call_sid: str) -> AgentCallManager | None:
        return self._calls.get(call_sid)


agent_calls = AgentCallRegistry()
