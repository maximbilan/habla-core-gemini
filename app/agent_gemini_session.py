"""Gemini Live session wrapper for Agent Mode (Twilio <-> Gemini audio plus instructions)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Awaitable, Callable

from app.config import (
    GEMINI_RECONNECT_BACKOFF_SECONDS,
    GOOGLE_API_KEY,
    GOOGLE_CLOUD_LOCATION,
    GOOGLE_CLOUD_PROJECT,
    IOS_AUDIO_SAMPLE_RATE,
    MAX_GEMINI_RECONNECT_ATTEMPTS,
    resolve_gemini_live_model,
    using_vertex_ai,
    validate_runtime_configuration,
)

try:
    from google import genai
    from google.genai import types as genai_types
except ImportError as exc:  # pragma: no cover
    raise RuntimeError("google-genai is required") from exc

logger = logging.getLogger(__name__)

_INPUT_KIND_AUDIO = "audio"
_INPUT_KIND_INSTRUCTION = "instruction"
_INPUT_KIND_STOP = "stop"
_ORPHAN_START_TOKENS = {
    "of",
    "to",
    "and",
    "or",
    "but",
    "then",
    "that",
    "which",
    "because",
}


class _ReconnectSession(Exception):
    pass


@dataclass(slots=True)
class _InputItem:
    kind: str
    payload: bytes | str | None = None


class AgentGeminiSession:
    def __init__(
        self,
        *,
        session_id: str,
        system_prompt: str,
        target_language_code: str,
        voice_name: str,
        on_audio_output: Callable[[bytes], Awaitable[None]],
        on_transcript: Callable[[str, str, bool], Awaitable[None]],
        on_agent_status: Callable[[str], Awaitable[None]],
        on_interrupted: Callable[[], Awaitable[None]],
        on_session_error: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        validate_runtime_configuration()

        self.session_id = session_id
        self.system_prompt = system_prompt
        self.target_language_code = target_language_code
        self.voice_name = voice_name
        self._model = resolve_gemini_live_model()

        self._on_audio_output = on_audio_output
        self._on_transcript = on_transcript
        self._on_agent_status = on_agent_status
        self._on_interrupted = on_interrupted
        self._on_session_error = on_session_error

        self._input_queue: asyncio.Queue[_InputItem] = asyncio.Queue(maxsize=256)
        self._runner_task: asyncio.Task[None] | None = None
        self._stop_requested = False
        self._last_status = ""
        self._pending_transcripts: dict[str, str] = {}
        self._agent_turn_fragments: list[str] = []

        if using_vertex_ai():
            self._client = genai.Client(
                vertexai=True,
                project=GOOGLE_CLOUD_PROJECT,
                location=GOOGLE_CLOUD_LOCATION,
            )
        else:
            self._client = genai.Client(api_key=GOOGLE_API_KEY)

    @property
    def is_active(self) -> bool:
        return self._runner_task is not None and not self._runner_task.done()

    async def start(self) -> None:
        if self._runner_task is not None:
            return
        self._runner_task = asyncio.create_task(self._run_forever())

    async def stop(self) -> None:
        self._stop_requested = True
        self._enqueue_sentinel()

        if self._runner_task:
            self._runner_task.cancel()
            try:
                await self._runner_task
            except asyncio.CancelledError:
                pass
            finally:
                self._runner_task = None

    async def send_audio(self, audio_chunk: bytes) -> None:
        if self._stop_requested:
            return
        self._enqueue_item(_InputItem(kind=_INPUT_KIND_AUDIO, payload=audio_chunk))

    async def inject_instruction(self, text: str) -> None:
        instruction = (text or "").strip()
        if not instruction or self._stop_requested:
            return
        self._enqueue_item(_InputItem(kind=_INPUT_KIND_INSTRUCTION, payload=instruction))

    async def _run_forever(self) -> None:
        reconnect_attempts = 0

        while not self._stop_requested:
            try:
                await self._run_single_session()
                if self._stop_requested:
                    break
                raise _ReconnectSession("session exited")
            except asyncio.CancelledError:
                break
            except _ReconnectSession as exc:
                if self._stop_requested:
                    break

                reconnect_attempts += 1
                if reconnect_attempts > MAX_GEMINI_RECONNECT_ATTEMPTS:
                    logger.error(
                        "[%s] agent Gemini reconnect limit reached (%d)",
                        self.session_id,
                        MAX_GEMINI_RECONNECT_ATTEMPTS,
                    )
                    await self._emit_session_error(
                        f"Gemini reconnect limit reached ({MAX_GEMINI_RECONNECT_ATTEMPTS})"
                    )
                    break

                logger.warning(
                    "[%s] reconnecting Gemini session (%d/%d): %s",
                    self.session_id,
                    reconnect_attempts,
                    MAX_GEMINI_RECONNECT_ATTEMPTS,
                    exc,
                )
                await self._emit_status("thinking")
                await asyncio.sleep(GEMINI_RECONNECT_BACKOFF_SECONDS * reconnect_attempts)
            except Exception:
                logger.exception("[%s] agent Gemini session crashed", self.session_id)
                await self._emit_session_error("Gemini session crashed")
                break

    async def _run_single_session(self) -> None:
        config = self._build_live_config()

        logger.info("[%s] opening Gemini Live model %s", self.session_id, self._model)
        async with self._client.aio.live.connect(model=self._model, config=config) as session:
            self._pending_transcripts.clear()
            self._agent_turn_fragments.clear()
            sender_task = asyncio.create_task(self._sender_loop(session))
            receiver_task = asyncio.create_task(self._receiver_loop(session))
            tasks = {sender_task, receiver_task}

            try:
                done, _ = await asyncio.wait(
                    tasks,
                    return_when=asyncio.FIRST_EXCEPTION,
                )

                for task in done:
                    exc = task.exception()
                    if exc:
                        raise exc

                if not self._stop_requested:
                    raise _ReconnectSession("session ended")
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    async def _sender_loop(self, session) -> None:
        while not self._stop_requested:
            item = await self._input_queue.get()

            if item.kind == _INPUT_KIND_STOP:
                return

            if item.kind == _INPUT_KIND_AUDIO:
                payload = item.payload
                if not isinstance(payload, (bytes, bytearray)) or not payload:
                    continue
                await session.send_realtime_input(
                    audio=genai_types.Blob(
                        data=bytes(payload),
                        mime_type=f"audio/pcm;rate={IOS_AUDIO_SAMPLE_RATE}",
                    )
                )
                continue

            if item.kind == _INPUT_KIND_INSTRUCTION:
                payload = item.payload
                if not isinstance(payload, str) or not payload.strip():
                    continue
                await self._send_instruction(session, payload.strip())

    async def _receiver_loop(self, session) -> None:
        try:
            while not self._stop_requested:
                saw_message = False
                async for message in session.receive():
                    saw_message = True
                    seen_transcript_signatures: set[str] = set()

                    audio_data = getattr(message, "data", None)
                    if audio_data:
                        await self._flush_pending_transcript(role="callee")
                        await self._emit_status("speaking")
                        await self._on_audio_output(audio_data)

                    server_content = getattr(message, "server_content", None)
                    turn_complete = False
                    if server_content:
                        if getattr(server_content, "interrupted", False):
                            self._pending_transcripts.pop("agent", None)
                            self._agent_turn_fragments.clear()
                            await self._on_interrupted()
                            await self._emit_status("listening")

                        await self._ingest_transcription_candidate(
                            role="callee",
                            tx_obj=getattr(server_content, "input_transcription", None),
                            seen_signatures=seen_transcript_signatures,
                        )
                        await self._ingest_transcription_candidate(
                            role="agent",
                            tx_obj=getattr(server_content, "output_transcription", None),
                            seen_signatures=seen_transcript_signatures,
                        )
                        for candidate_text in self._extract_model_turn_text_candidates(server_content):
                            await self._ingest_text_candidate(
                                role="agent",
                                text=candidate_text,
                                seen_signatures=seen_transcript_signatures,
                            )

                        turn_complete = bool(getattr(server_content, "turn_complete", False))

                    # Some SDK variants expose transcriptions directly on the message object.
                    await self._ingest_transcription_candidate(
                        role="callee",
                        tx_obj=getattr(message, "input_transcription", None),
                        seen_signatures=seen_transcript_signatures,
                    )
                    await self._ingest_transcription_candidate(
                        role="agent",
                        tx_obj=getattr(message, "output_transcription", None),
                        seen_signatures=seen_transcript_signatures,
                    )

                    # Some model responses provide richer text here than output_transcription.
                    await self._ingest_text_candidate(
                        role="agent",
                        text=getattr(message, "text", None),
                        seen_signatures=seen_transcript_signatures,
                    )

                    if turn_complete:
                        await self._flush_all_pending_transcripts()
                        await self._emit_status("listening")

                    go_away = getattr(message, "go_away", None)
                    if go_away is not None:
                        raise _ReconnectSession("server requested go_away")

                if self._stop_requested:
                    return

                # google-genai AsyncSession.receive() returns a single model turn and
                # exits on turn_complete. Continue listening on the same WS session.
                if saw_message:
                    await self._flush_all_pending_transcripts()
                    continue

                raise _ReconnectSession("receive loop ended")
        except Exception as exc:
            if _is_graceful_api_close(exc):
                if self._stop_requested:
                    return
                raise _ReconnectSession("receive loop ended (1000)") from exc
            raise

    async def _ingest_transcription_candidate(
        self,
        *,
        role: str,
        tx_obj,
        seen_signatures: set[str],
    ) -> None:
        if tx_obj is None:
            return

        text = getattr(tx_obj, "text", None)
        if not isinstance(text, str) or not text.strip():
            return

        cleaned = text.strip()
        is_final = self._transcription_finality(tx_obj)
        signature = f"{role}|{cleaned.lower()}|{is_final!r}"
        if signature in seen_signatures:
            return
        seen_signatures.add(signature)

        # Match the old backend behavior more closely: emit agent transcript as
        # turn-level text (at turn boundary), not per-fragment updates.
        if role == "agent":
            self._add_agent_fragment(cleaned)
            self._pending_transcripts[role] = self._build_agent_turn_text()
            return

        if is_final is True:
            self._pending_transcripts.pop(role, None)
            await self._emit_final_transcript(role=role, text=cleaned)
            return

        # Unknown/partial transcription: keep the latest text and flush at turn boundaries.
        self._pending_transcripts[role] = self._coalesce_partial_transcript(
            previous=self._pending_transcripts.get(role),
            incoming=cleaned,
        )
        if role == "callee":
            await self._emit_status("listening")

    async def _ingest_text_candidate(
        self,
        *,
        role: str,
        text: str | None,
        seen_signatures: set[str],
    ) -> None:
        if not isinstance(text, str):
            return
        cleaned = text.strip()
        if not cleaned:
            return

        normalized_text = cleaned.lower()
        if f"{role}|{normalized_text}|True" in seen_signatures:
            return

        signature = f"{role}|{normalized_text}|{None!r}"
        if signature in seen_signatures:
            return
        seen_signatures.add(signature)

        if role == "agent":
            self._add_agent_fragment(cleaned)
            self._pending_transcripts[role] = self._build_agent_turn_text()
            return

        self._pending_transcripts[role] = self._coalesce_partial_transcript(
            previous=self._pending_transcripts.get(role),
            incoming=cleaned,
        )

    async def _flush_pending_transcript(self, *, role: str) -> None:
        if role == "agent":
            pending = self._build_agent_turn_text()
            fragments = getattr(self, "_agent_turn_fragments", None)
            if fragments is not None:
                fragments.clear()
            self._pending_transcripts.pop(role, None)
        else:
            pending = self._pending_transcripts.pop(role, None)
        if not pending:
            return
        await self._emit_final_transcript(role=role, text=pending)

    async def _flush_all_pending_transcripts(self) -> None:
        await self._flush_pending_transcript(role="callee")
        await self._flush_pending_transcript(role="agent")

    async def _emit_final_transcript(self, *, role: str, text: str) -> None:
        cleaned = (text or "").strip()
        if not cleaned:
            return

        if role == "callee":
            await self._emit_status("listening")
        elif role == "agent":
            await self._emit_status("thinking")

        await self._on_transcript(role, cleaned, True)

    def _transcription_finality(self, tx_obj) -> bool | None:
        for field in (
            "is_final",
            "finished",
            "final",
            "done",
            "complete",
        ):
            value = getattr(tx_obj, field, None)
            if isinstance(value, bool):
                return value
            if isinstance(value, str):
                normalized = value.strip().lower()
                if normalized in {"true", "final", "done", "complete", "completed", "finished"}:
                    return True
                if normalized in {"false", "partial", "interim", "in_progress", "inprogress"}:
                    return False
        return None

    def _coalesce_partial_transcript(self, *, previous: str | None, incoming: str) -> str:
        if not previous:
            return incoming

        prev_norm = " ".join(previous.strip().lower().split())
        new_norm = " ".join(incoming.strip().lower().split())

        if prev_norm == new_norm:
            return incoming if len(incoming) >= len(previous) else previous

        if new_norm.startswith(prev_norm) or prev_norm.startswith(new_norm):
            return incoming if len(incoming) >= len(previous) else previous

        # Avoid replacing a rich partial sentence with a short trailing fragment.
        if len(incoming) >= int(len(previous) * 0.75):
            return incoming

        return previous

    def _add_agent_fragment(self, fragment: str) -> None:
        if not hasattr(self, "_agent_turn_fragments"):
            self._agent_turn_fragments = []

        cleaned = " ".join(fragment.strip().split())
        if not cleaned:
            return

        normalized = cleaned.lower()
        if any(normalized == existing.lower() for existing in self._agent_turn_fragments):
            return

        # Preserve arrival order; late prefix fragments can still be stitched
        # back to the front by bidirectional merge scoring.
        self._agent_turn_fragments.append(cleaned)
        self._agent_turn_fragments = self._agent_turn_fragments[-20:]

    def _build_agent_turn_text(self) -> str:
        fragments = getattr(self, "_agent_turn_fragments", [])
        if not fragments:
            return ""

        merged = fragments[0]
        for fragment in fragments[1:]:
            merged = self._merge_fragment_bidirectional(merged, fragment)
        return merged

    def _merge_fragment_bidirectional(self, current: str, incoming: str) -> str:
        forward = self._merge_or_replace_agent_text(current, incoming)
        backward = self._merge_or_replace_agent_text(incoming, current)
        if forward == backward:
            return forward
        return self._choose_better_merged_text(forward, backward)

    def _choose_better_merged_text(self, left: str, right: str) -> str:
        if self._is_noisy_question_tail_extension(base=left, candidate=right):
            return left
        if self._is_noisy_question_tail_extension(base=right, candidate=left):
            return right

        left_score = self._merged_text_score(left)
        right_score = self._merged_text_score(right)

        if right_score > left_score:
            return right
        if left_score > right_score:
            return left
        if len(right) > len(left):
            return right
        return left

    def _merged_text_score(self, text: str) -> int:
        tokens = text.strip().lower().split()
        if not tokens:
            return -10_000

        score = len(tokens)
        if tokens[0] in _ORPHAN_START_TOKENS:
            score -= 5
        if tokens[0] in {"is", "are", "was", "were"}:
            score -= 3
        return score

    def _is_noisy_question_tail_extension(self, *, base: str, candidate: str) -> bool:
        base_norm = " ".join(base.strip().lower().split())
        candidate_norm = " ".join(candidate.strip().lower().split())
        if not base_norm or not candidate_norm:
            return False
        if not candidate_norm.startswith(base_norm):
            return False

        tail = candidate_norm[len(base_norm):].strip()
        if not tail:
            return False

        tail_words = tail.split()
        return len(tail_words) <= 2 and tail.endswith("?")

    def _merge_or_replace_agent_text(self, current: str, incoming: str) -> str:
        current_norm = " ".join(current.strip().lower().split())
        incoming_norm = " ".join(incoming.strip().lower().split())
        if not current_norm:
            return incoming
        if not incoming_norm:
            return current

        current_word_count = len(current_norm.split())
        incoming_word_count = len(incoming_norm.split())
        # Prefer richer follow-up text over very short/ambiguous question fragments.
        # Keep short greetings (for example "Good morning.") instead of replacing them.
        if (
            current_word_count <= 2
            and incoming_word_count >= 6
            and current.strip().endswith("?")
            and incoming[:1].isupper()
        ):
            return incoming

        if incoming_norm == current_norm:
            return incoming if len(incoming) >= len(current) else current

        if incoming_norm.startswith(current_norm) or current_norm.startswith(incoming_norm):
            return incoming if len(incoming) >= len(current) else current

        if incoming_norm in current_norm:
            return current
        if current_norm in incoming_norm:
            return incoming

        return self._merge_fragment_text(current, incoming)

    def _merge_fragment_text(self, left: str, right: str) -> str:
        if not left:
            return right
        if not right:
            return left

        left_tokens = left.split()
        right_tokens = right.split()
        if not left_tokens or not right_tokens:
            return left if len(left) >= len(right) else right

        left_norm = [token.lower() for token in left_tokens]
        right_norm = [token.lower() for token in right_tokens]

        max_overlap = min(len(left_norm), len(right_norm), 6)
        overlap = 0
        for size in range(max_overlap, 0, -1):
            if left_norm[-size:] == right_norm[:size]:
                overlap = size
                break

        if overlap > 0:
            combined_tokens = left_tokens + right_tokens[overlap:]
            return " ".join(combined_tokens)

        if right_norm[-1:] == left_norm[:1]:
            return right

        return f"{left} {right}"

    def _extract_model_turn_text_candidates(self, server_content) -> list[str]:
        model_turn = getattr(server_content, "model_turn", None)
        if model_turn is None:
            return []

        parts = getattr(model_turn, "parts", None) or []
        results: list[str] = []
        for part in parts:
            text = getattr(part, "text", None)
            if not isinstance(text, str):
                continue
            cleaned = text.strip()
            if cleaned:
                results.append(cleaned)
        return results

    async def _send_instruction(self, session, instruction: str) -> None:
        await self._emit_status("thinking")

        typed_content = genai_types.Content(
            role="user",
            parts=[genai_types.Part(text=instruction)],
        )
        dict_content = {
            "role": "user",
            "parts": [{"text": instruction}],
        }

        async def _try_send(coro_factory) -> bool:
            try:
                await coro_factory()
                return True
            except TypeError:
                return False
            except AttributeError:
                return False
            except Exception as exc:
                # Keep trying alternate SDK call shapes only for obvious signature/shape mismatches.
                msg = str(exc).lower()
                if any(
                    token in msg
                    for token in (
                        "unexpected keyword",
                        "missing required",
                        "positional argument",
                        "validation",
                        "invalid type",
                        "not supported",
                    )
                ):
                    return False
                raise

        if hasattr(session, "send_client_content"):
            if await _try_send(
                lambda: session.send_client_content(turns=[typed_content], turn_complete=True)
            ):
                return
            if await _try_send(
                lambda: session.send_client_content(turns=typed_content, turn_complete=True)
            ):
                return
            if await _try_send(
                lambda: session.send_client_content(turns=[dict_content], turn_complete=True)
            ):
                return
            if await _try_send(
                lambda: session.send_client_content(turns=dict_content, turn_complete=True)
            ):
                return

        if hasattr(session, "send"):
            if await _try_send(lambda: session.send(input=instruction, end_of_turn=True)):
                return
            if await _try_send(lambda: session.send(instruction)):
                return

        raise RuntimeError("Gemini Live instruction API surface not available in current SDK version")

    def _build_live_config(self) -> dict:
        return {
            # Native audio Live model currently accepts at most one response modality.
            "response_modalities": ["AUDIO"],
            "system_instruction": self.system_prompt,
            "speech_config": {
                "language_code": self.target_language_code,
                "voice_config": {
                    "prebuilt_voice_config": {
                        "voice_name": self.voice_name,
                    }
                },
            },
            "input_audio_transcription": {},
            "output_audio_transcription": {},
        }

    async def _emit_status(self, status: str) -> None:
        if status == self._last_status:
            return
        self._last_status = status
        await self._on_agent_status(status)

    async def _emit_session_error(self, message: str) -> None:
        if not self._on_session_error:
            return
        await self._on_session_error(message)

    def _enqueue_item(self, item: _InputItem) -> None:
        try:
            self._input_queue.put_nowait(item)
        except asyncio.QueueFull:
            # Keep most recent control/audio messages for low latency.
            try:
                _ = self._input_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            self._input_queue.put_nowait(item)

    def _enqueue_sentinel(self) -> None:
        self._enqueue_item(_InputItem(kind=_INPUT_KIND_STOP))


def _is_graceful_api_close(exc: Exception) -> bool:
    api_error_cls = getattr(getattr(genai, "errors", None), "APIError", None)
    if api_error_cls is None or not isinstance(exc, api_error_cls):
        return False

    for attr in ("status_code", "code"):
        code = getattr(exc, attr, None)
        if code is None:
            continue
        if str(code) == "1000":
            return True

    return str(exc).startswith("1000 ")
