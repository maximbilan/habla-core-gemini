from __future__ import annotations

import asyncio
from types import SimpleNamespace

from app.gemini_client import GeminiEvent, GeminiLiveBridge


def test_receiver_loop_continues_across_turn_boundaries() -> None:
    bridge = object.__new__(GeminiLiveBridge)
    bridge._stop_requested = False
    events: list[GeminiEvent] = []

    async def _emit_event(event: GeminiEvent) -> None:
        events.append(event)
        if len([item for item in events if item.kind == "audio"]) >= 2:
            bridge._stop_requested = True

    bridge._emit_event = _emit_event

    class _FakeSession:
        def __init__(self) -> None:
            self._turn_index = 0
            self._turns = [
                [
                    SimpleNamespace(
                        data=b"a",
                        server_content=SimpleNamespace(
                            interrupted=False,
                            input_transcription=SimpleNamespace(text="hola"),
                            output_transcription=SimpleNamespace(text="hello"),
                        ),
                        go_away=None,
                    )
                ],
                [
                    SimpleNamespace(
                        data=b"b",
                        server_content=SimpleNamespace(
                            interrupted=False,
                            input_transcription=None,
                            output_transcription=SimpleNamespace(text="second"),
                        ),
                        go_away=None,
                    )
                ],
            ]

        def receive(self):
            turn = self._turns[self._turn_index] if self._turn_index < len(self._turns) else []
            self._turn_index += 1

            async def _iterator():
                for message in turn:
                    yield message

            return _iterator()

    async def _run() -> None:
        await bridge._receiver_loop(_FakeSession())

    asyncio.run(_run())

    assert [event.kind for event in events if event.kind == "audio"] == ["audio", "audio"]
    # Call mode is audio-only for lower latency; transcriptions are agent-mode only.
    assert [event.text for event in events if event.kind == "output_transcription"] == []
