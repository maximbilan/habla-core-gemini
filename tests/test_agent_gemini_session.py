from __future__ import annotations

import asyncio
from types import SimpleNamespace

from app.agent_gemini_session import AgentGeminiSession


def _build_test_session() -> tuple[AgentGeminiSession, list[str], list[tuple[str, str, bool]]]:
    session = object.__new__(AgentGeminiSession)
    session._pending_transcripts = {}
    session._last_status = ""

    statuses: list[str] = []
    transcripts: list[tuple[str, str, bool]] = []

    async def _on_agent_status(status: str) -> None:
        statuses.append(status)

    async def _on_transcript(role: str, text: str, is_final: bool) -> None:
        transcripts.append((role, text, is_final))

    session._on_agent_status = _on_agent_status
    session._on_transcript = _on_transcript
    return session, statuses, transcripts


def test_transcription_finality_recognizes_bool_and_string_states() -> None:
    session = object.__new__(AgentGeminiSession)

    assert session._transcription_finality(SimpleNamespace(is_final=True)) is True
    assert session._transcription_finality(SimpleNamespace(finished=False)) is False
    assert session._transcription_finality(SimpleNamespace(final="complete")) is True
    assert session._transcription_finality(SimpleNamespace(done="partial")) is False
    assert session._transcription_finality(SimpleNamespace(text="hola")) is None


def test_unknown_finality_is_buffered_then_flushed_once() -> None:
    session, statuses, transcripts = _build_test_session()

    async def _run() -> None:
        await session._ingest_transcription_candidate(
            role="agent",
            tx_obj=SimpleNamespace(text="Hola, buenos dias"),
            seen_signatures=set(),
        )
        assert transcripts == []
        assert session._pending_transcripts == {"agent": "Hola, buenos dias"}

        await session._flush_all_pending_transcripts()

    asyncio.run(_run())

    assert transcripts == [("agent", "Hola, buenos dias", True)]
    assert statuses == ["thinking"]


def test_same_message_dual_transcription_surface_is_deduped() -> None:
    session, statuses, transcripts = _build_test_session()

    async def _run() -> None:
        seen: set[str] = set()
        tx_obj = SimpleNamespace(text="Necesito confirmar una reserva", is_final=True)
        await session._ingest_transcription_candidate(
            role="agent",
            tx_obj=tx_obj,
            seen_signatures=seen,
        )
        await session._ingest_transcription_candidate(
            role="agent",
            tx_obj=tx_obj,
            seen_signatures=seen,
        )

    asyncio.run(_run())

    assert transcripts == [("agent", "Necesito confirmar una reserva", True)]
    assert statuses == ["thinking"]

