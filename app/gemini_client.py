"""Gemini Live API bidirectional audio bridge."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from app.config import (
    AUDIO_QUEUE_MAX_CHUNKS,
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
from app.language_support import build_translation_system_prompt

try:
    from google import genai
    from google.genai import types as genai_types
except ImportError as exc:  # pragma: no cover
    raise RuntimeError(
        "google-genai is required. Install dependencies from requirements.txt"
    ) from exc

logger = logging.getLogger(__name__)

FAST_ENDPOINT_PREFIX_PADDING_MS = 40
FAST_ENDPOINT_SILENCE_DURATION_MS = 180


class _ReconnectSession(Exception):
    """Raised internally when the current Live session should be recreated."""


@dataclass(slots=True)
class GeminiEvent:
    kind: str
    audio: bytes | None = None
    text: str | None = None
    detail: str | None = None


class GeminiLiveBridge:
    """Owns one logical Gemini connection with reconnect and event fan-out."""

    def __init__(
        self,
        *,
        call_sid: str,
        source_language: str,
        target_language: str,
        voice_name: str,
    ) -> None:
        validate_runtime_configuration()

        self.call_sid = call_sid
        self.source_language = source_language
        self.target_language = target_language
        self.voice_name = voice_name
        self._model = resolve_gemini_live_model()

        self._audio_queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=AUDIO_QUEUE_MAX_CHUNKS)
        self._event_queue: asyncio.Queue[GeminiEvent | None] = asyncio.Queue()
        self._runner_task: asyncio.Task[None] | None = None

        self._stop_requested = False
        self._events_closed = False

        if using_vertex_ai():
            self._client = genai.Client(
                vertexai=True,
                project=GOOGLE_CLOUD_PROJECT,
                location=GOOGLE_CLOUD_LOCATION,
            )
        else:
            self._client = genai.Client(api_key=GOOGLE_API_KEY)

    async def start(self) -> None:
        if self._runner_task is not None:
            return
        self._runner_task = asyncio.create_task(self._run_forever())

    async def close(self) -> None:
        self._stop_requested = True
        self._enqueue_audio_sentinel()

        if self._runner_task:
            self._runner_task.cancel()
            try:
                await self._runner_task
            except asyncio.CancelledError:
                pass
            finally:
                self._runner_task = None

        await self._close_event_queue()

    async def send_audio(self, audio_chunk: bytes) -> None:
        if self._stop_requested:
            return

        try:
            self._audio_queue.put_nowait(audio_chunk)
        except asyncio.QueueFull:
            # Drop oldest chunk to keep latency bounded under backpressure.
            try:
                _ = self._audio_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            self._audio_queue.put_nowait(audio_chunk)

    async def events(self):
        while True:
            event = await self._event_queue.get()
            if event is None:
                break
            yield event

    async def _run_forever(self) -> None:
        reconnect_attempts = 0

        while not self._stop_requested:
            try:
                await self._run_single_session()
                if self._stop_requested:
                    break
                raise _ReconnectSession("Session exited without explicit stop")
            except asyncio.CancelledError:
                break
            except _ReconnectSession as exc:
                if self._stop_requested:
                    break

                reconnect_attempts += 1
                if reconnect_attempts > MAX_GEMINI_RECONNECT_ATTEMPTS:
                    await self._emit_event(
                        GeminiEvent(
                            kind="error",
                            detail=(
                                "Gemini Live session exceeded max reconnect attempts "
                                f"({MAX_GEMINI_RECONNECT_ATTEMPTS})"
                            ),
                        )
                    )
                    break

                await self._emit_event(
                    GeminiEvent(
                        kind="status",
                        detail=(
                            f"reconnecting ({reconnect_attempts}/{MAX_GEMINI_RECONNECT_ATTEMPTS}): "
                            f"{exc}"
                        ),
                    )
                )
                await asyncio.sleep(GEMINI_RECONNECT_BACKOFF_SECONDS * reconnect_attempts)
            except Exception as exc:
                logger.exception("[%s] Gemini runner crashed", self.call_sid)
                await self._emit_event(
                    GeminiEvent(kind="error", detail=f"Gemini stream error: {exc}")
                )
                break

        await self._close_event_queue()

    async def _run_single_session(self) -> None:
        config = {
            "response_modalities": ["AUDIO"],
            "system_instruction": build_translation_system_prompt(
                self.source_language,
                self.target_language,
            ),
            "realtime_input_config": {
                "automatic_activity_detection": {
                    "disabled": False,
                    "start_of_speech_sensitivity": "START_SENSITIVITY_HIGH",
                    "end_of_speech_sensitivity": "END_SENSITIVITY_HIGH",
                    "prefix_padding_ms": FAST_ENDPOINT_PREFIX_PADDING_MS,
                    "silence_duration_ms": FAST_ENDPOINT_SILENCE_DURATION_MS,
                }
            },
            "speech_config": {
                "language_code": self.target_language,
                "voice_config": {
                    "prebuilt_voice_config": {
                        "voice_name": self.voice_name,
                    }
                },
            },
            "input_audio_transcription": {},
            "output_audio_transcription": {},
        }

        await self._emit_event(
            GeminiEvent(kind="status", detail=f"connecting model={self._model}")
        )

        logger.info("[%s] opening Gemini Live model %s", self.call_sid, self._model)
        async with self._client.aio.live.connect(model=self._model, config=config) as session:
            await self._emit_event(GeminiEvent(kind="status", detail="connected"))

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
                    raise _ReconnectSession("Gemini session ended")
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    async def _sender_loop(self, session) -> None:
        while not self._stop_requested:
            chunk = await self._audio_queue.get()
            if chunk is None:
                return

            await session.send_realtime_input(
                audio=genai_types.Blob(
                    data=chunk,
                    mime_type=f"audio/pcm;rate={IOS_AUDIO_SAMPLE_RATE}",
                )
            )

    async def _receiver_loop(self, session) -> None:
        try:
            while not self._stop_requested:
                saw_message = False
                async for message in session.receive():
                    saw_message = True
                    audio_data = getattr(message, "data", None)
                    if audio_data:
                        await self._emit_event(
                            GeminiEvent(kind="audio", audio=audio_data)
                        )

                    server_content = getattr(message, "server_content", None)
                    if server_content:
                        if getattr(server_content, "interrupted", False):
                            await self._emit_event(GeminiEvent(kind="interrupted"))

                        input_tx = getattr(server_content, "input_transcription", None)
                        input_text = getattr(input_tx, "text", None) if input_tx else None
                        if input_text:
                            await self._emit_event(
                                GeminiEvent(kind="input_transcription", text=input_text)
                            )

                        output_tx = getattr(server_content, "output_transcription", None)
                        output_text = getattr(output_tx, "text", None) if output_tx else None
                        if output_text:
                            await self._emit_event(
                                GeminiEvent(kind="output_transcription", text=output_text)
                            )

                    go_away = getattr(message, "go_away", None)
                    if go_away is not None:
                        detail = "go_away"
                        time_left = getattr(go_away, "time_left", None)
                        if time_left is not None:
                            detail = f"go_away time_left={time_left}"
                        raise _ReconnectSession(detail)

                if self._stop_requested:
                    return

                # google-genai AsyncSession.receive() yields one model turn then exits.
                if saw_message:
                    continue

                raise _ReconnectSession("Gemini receive stream closed")
        except Exception as exc:
            if _is_graceful_api_close(exc):
                if self._stop_requested:
                    return
                raise _ReconnectSession("Gemini receive stream closed (1000)") from exc
            raise

    async def _emit_event(self, event: GeminiEvent) -> None:
        if self._events_closed:
            return
        await self._event_queue.put(event)

    async def _close_event_queue(self) -> None:
        if self._events_closed:
            return
        self._events_closed = True
        await self._event_queue.put(None)

    def _enqueue_audio_sentinel(self) -> None:
        try:
            self._audio_queue.put_nowait(None)
        except asyncio.QueueFull:
            try:
                _ = self._audio_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            self._audio_queue.put_nowait(None)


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
