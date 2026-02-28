"""Agent Mode lifecycle manager and in-memory registry."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field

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
    GEMINI_VOICE_NAME,
)
from app.language_support import resolve_supported_language
from app.critical_info import CriticalInfoTracker
from app.goal_tracker import GoalTracker, normalize_goal_required_fields
from app.twilio_client import end_twilio_call

logger = logging.getLogger(__name__)

RUNTIME_COACHING_COOLDOWN_SECONDS = 0.75
MAX_RECENT_AGENT_TURNS = 6
AGENT_REPETITION_WINDOW = 4
AGENT_REPETITION_SIMILARITY_THRESHOLD = 0.84
MAX_GOAL_FOLLOWUP_ATTEMPTS = 2


@dataclass(slots=True)
class AgentCallConfig:
    to_number: str
    from_number: str | None
    prompt: str
    user_name: str
    language: str = DEFAULT_TARGET_LANGUAGE
    voice_name: str = GEMINI_VOICE_NAME
    goal_objective: str = ""
    goal_required_fields: list[str] = field(default_factory=list)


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
        self._recent_agent_turns_normalized: list[str] = []
        self._last_runtime_coaching_monotonic = 0.0
        self._has_callee_uttered = False
        self._critical_tracker = CriticalInfoTracker()
        self._goal_tracker = GoalTracker(
            objective=config.goal_objective or config.prompt,
            required_fields=normalize_goal_required_fields(config.goal_required_fields),
        )
        self._goal_followup_attempts = 0
        self._last_goal_followup_signature = ""
        self._last_goal_progress_signature = ""
        self._goal_result_sent = False
        self._translation_tasks: set[asyncio.Task] = set()

    def status_payload(self) -> dict:
        goal_result = self._goal_tracker.result_payload() if self._goal_tracker.enabled else None
        return {
            "call_sid": self.call_sid,
            "status": self.status,
            "transcript": [
                {
                    "role": entry.role,
                    "text_original": entry.text_original,
                    "text_en": entry.text_en,
                    "timestamp": entry.timestamp,
                }
                for entry in self.transcript.entries
            ],
            "verified_facts": self._critical_tracker.summary_facts(),
            "goal_result": goal_result,
        }

    async def attach_ios_websocket(self, ws: WebSocket) -> None:
        self.ios_websocket = ws
        await self._send_ios({"type": "status", "status": self.status})

        for entry in self.transcript.entries:
            await self._send_ios(
                {
                    "type": "transcript",
                    "role": entry.role,
                    "text_original": entry.text_original,
                    "text_en": entry.text_en,
                    "timestamp": entry.timestamp,
                }
            )

        await self._send_verified_facts_summary()
        await self._send_goal_progress(force=True)
        if self.status in {"ended", "failed"}:
            await self._send_goal_result_summary(force=True)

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
        if await self._request_goal_followup_if_needed():
            return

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

        await self._wait_for_translation_tasks(timeout=1.2)
        await self._send_verified_facts_summary()
        await self._send_goal_progress(force=True)
        await self._send_goal_result_summary(force=True)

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
        if role == "callee":
            self._has_callee_uttered = True
        if self._is_control_transcript_payload(cleaned):
            return
        if role == "agent" and self._is_repetitive_agent_turn(cleaned):
            await self._inject_runtime_instruction(
                "You are repeating prior phrasing. Rephrase naturally in one short sentence, "
                "acknowledge the callee's latest point, and ask at most one focused follow-up question."
            )
        if not self._should_emit_transcript(role, cleaned):
            return

        entry = self.transcript.add_entry(role, cleaned)

        await self._send_critical_confirmations(
            self._critical_tracker.observe_text(role=role, text=cleaned)
        )
        await self._send_verified_facts_summary()
        self._goal_tracker.observe_text(role=role, text=cleaned)
        await self._send_goal_progress()
        await self._send_ios(
            {
                "type": "transcript",
                "role": role,
                "text_original": cleaned,
                "text_en": None,
                "timestamp": entry.timestamp,
            }
        )

        async def _translate_and_emit() -> None:
            try:
                translated = await self.transcript.translate_to_english(cleaned)
                entry.text_en = translated
                await self._send_ios(
                    {
                        "type": "transcript_update",
                        "role": role,
                        "text_original": cleaned,
                        "text_en": translated,
                        "timestamp": entry.timestamp,
                    }
                )

                await self._send_critical_confirmations(
                    self._critical_tracker.observe_translation_pair(
                        source_text=cleaned,
                        translated_text=translated,
                    )
                )
                await self._send_verified_facts_summary()
                self._goal_tracker.observe_translation_pair(
                    source_text=cleaned,
                    translated_text=translated,
                )
                await self._send_goal_progress()
            except Exception as exc:
                logger.warning("[%s] translation failed: %s", self.call_sid, exc)

        self._track_translation_task(asyncio.create_task(_translate_and_emit()))

        if role == "agent" and self._has_callee_uttered and self._should_auto_end_after_agent_turn(cleaned):
            if await self._request_goal_followup_if_needed():
                return
            self._schedule_auto_end_after_farewell()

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
                goal_objective=self.config.goal_objective,
                goal_required_fields=self.config.goal_required_fields,
            )

            self.gemini_session = AgentGeminiSession(
                session_id=f"agent-{self.call_sid}",
                system_prompt=system_prompt,
                target_language_code=self._callee_language.code,
                voice_name=self.config.voice_name,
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

    async def _send_critical_confirmations(self, prompts) -> None:
        for prompt in prompts:
            await self._send_ios(prompt.to_payload())

    async def _send_verified_facts_summary(self) -> None:
        summary = self._critical_tracker.summary_payload()
        facts = summary.get("facts", [])
        if not facts:
            return
        await self._send_ios(summary)

    async def _send_goal_progress(self, *, force: bool = False) -> None:
        if not self._goal_tracker.enabled:
            return

        payload = self._goal_tracker.progress_payload()
        signature = json.dumps(payload, sort_keys=True, ensure_ascii=True)
        if not force and signature == self._last_goal_progress_signature:
            return

        self._last_goal_progress_signature = signature
        await self._send_ios(payload)

    async def _send_goal_result_summary(self, *, force: bool = False) -> None:
        if not self._goal_tracker.enabled:
            return
        if self._goal_result_sent and not force:
            return

        payload = self._goal_tracker.result_payload()
        await self._send_ios(payload)
        self._goal_result_sent = True

    async def _request_goal_followup_if_needed(self) -> bool:
        if not self._goal_tracker.enabled:
            return False
        await self._wait_for_translation_tasks(timeout=0.6)

        if self._goal_followup_attempts >= MAX_GOAL_FOLLOWUP_ATTEMPTS:
            return False
        if not self._goal_tracker.needs_follow_up():
            return False

        missing_signature = "|".join(self._goal_tracker.missing_fields())
        if self._last_goal_followup_signature == missing_signature:
            return False

        instruction = self._goal_tracker.build_follow_up_instruction()
        if not instruction:
            return False

        self._last_goal_followup_signature = missing_signature
        self._goal_followup_attempts += 1
        await self._inject_runtime_instruction(instruction, force=True)
        await self._send_goal_progress(force=True)
        return True

    def _track_translation_task(self, task: asyncio.Task) -> None:
        self._translation_tasks.add(task)
        task.add_done_callback(lambda done: self._translation_tasks.discard(done))

    async def _wait_for_translation_tasks(self, *, timeout: float) -> None:
        if not self._translation_tasks:
            return
        pending = [task for task in self._translation_tasks if not task.done()]
        if not pending:
            return
        done, _ = await asyncio.wait(pending, timeout=timeout)
        for task in done:
            self._translation_tasks.discard(task)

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

    async def _inject_runtime_instruction(self, instruction: str, *, force: bool = False) -> None:
        if not instruction.strip():
            return
        if not self.gemini_session or not self.gemini_session.is_active:
            return

        now = asyncio.get_running_loop().time()
        if (
            not force
            and self._last_runtime_coaching_monotonic > 0
            and now - self._last_runtime_coaching_monotonic < RUNTIME_COACHING_COOLDOWN_SECONDS
        ):
            return

        self._last_runtime_coaching_monotonic = now
        try:
            await self.gemini_session.inject_instruction(instruction.strip())
        except Exception as exc:
            logger.warning("[%s] failed injecting runtime instruction: %s", self.call_sid, exc)

    def _is_repetitive_agent_turn(self, text: str) -> bool:
        normalized = self._normalize_transcript(text)
        if not normalized:
            return False

        recent = self._recent_agent_turns_normalized[-AGENT_REPETITION_WINDOW:]
        repetitive = any(
            self._agent_turn_similarity(normalized, previous) >= AGENT_REPETITION_SIMILARITY_THRESHOLD
            for previous in recent
        )

        self._recent_agent_turns_normalized.append(normalized)
        if len(self._recent_agent_turns_normalized) > MAX_RECENT_AGENT_TURNS:
            self._recent_agent_turns_normalized = self._recent_agent_turns_normalized[
                -MAX_RECENT_AGENT_TURNS:
            ]
        return repetitive

    def _agent_turn_similarity(self, left: str, right: str) -> float:
        if not left or not right:
            return 0.0
        if left == right:
            return 1.0
        if left in right or right in left:
            shorter = min(len(left), len(right))
            longer = max(len(left), len(right))
            return (shorter / longer) if longer else 0.0

        left_tokens = set(left.split())
        right_tokens = set(right.split())
        if not left_tokens or not right_tokens:
            return 0.0

        overlap = len(left_tokens.intersection(right_tokens))
        return overlap / max(len(left_tokens), len(right_tokens))

    def _is_control_transcript_payload(self, text: str) -> bool:
        stripped = text.strip()
        lowered = stripped.lower()
        if lowered.startswith("[additional instruction from caller]"):
            return True

        if not (stripped.startswith("{") and stripped.endswith("}")):
            return False

        try:
            decoded = json.loads(stripped)
        except json.JSONDecodeError:
            return False

        if not isinstance(decoded, dict):
            return False

        known_control_keys = {"interrupted", "event", "type", "status", "reason"}
        return bool(known_control_keys.intersection(decoded.keys())) or len(decoded) <= 3

    def _schedule_auto_end_after_farewell(self) -> None:
        if self._ending:
            return
        if self._auto_end_task and not self._auto_end_task.done():
            return

        async def _auto_end_later() -> None:
            await asyncio.sleep(AGENT_AUTO_END_DELAY_SECONDS)
            if not self._ending:
                await self.end_call()

        logger.info("[%s] scheduling automatic call end after farewell", self.call_sid)
        self._auto_end_task = asyncio.create_task(_auto_end_later())

    def _should_auto_end_after_agent_turn(self, text: str) -> bool:
        normalized = self._normalize_for_intent_detection(text)
        if not normalized:
            return False

        if "?" in text:
            return False

        continuation_markers = (
            "confirm",
            "follow up",
            "let me check",
            "one moment",
            "need to",
            "i need",
            "could you",
            "can you",
            "would you",
            "please",
        )
        if any(marker in normalized for marker in continuation_markers):
            return False

        goodbye_markers = (
            "goodbye",
            "bye",
            "bye bye",
            "talk to you later",
            "have a good day",
            "have a great day",
            "take care",
        )
        closing_markers = (
            "thank you for your help",
            "thanks for your help",
            "thanks for your time",
            "that is all",
            "thats all",
            "no more questions",
            "nothing else",
            "that should be everything",
            "we are all set",
        )

        return any(marker in normalized for marker in goodbye_markers) or any(
            marker in normalized for marker in closing_markers
        )

    def _normalize_for_intent_detection(self, text: str) -> str:
        normalized = " ".join(text.strip().lower().split())
        normalized = "".join(
            ch for ch in unicodedata.normalize("NFKD", normalized) if not unicodedata.combining(ch)
        )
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
