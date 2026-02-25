from __future__ import annotations

import asyncio
from types import SimpleNamespace

from app.agent_gemini_session import AgentGeminiSession


def _build_test_session() -> tuple[AgentGeminiSession, list[str], list[tuple[str, str, bool]]]:
    session = object.__new__(AgentGeminiSession)
    session._pending_transcripts = {}
    session._agent_turn_fragments = []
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
        await session._flush_pending_transcript(role="agent")

    asyncio.run(_run())

    assert transcripts == [("agent", "Necesito confirmar una reserva", True)]
    assert statuses == ["thinking"]


def test_partial_transcript_coalescing_keeps_richer_sentence() -> None:
    session = object.__new__(AgentGeminiSession)

    assert (
        session._coalesce_partial_transcript(
            previous="Si, es posible entregar dos botellas por semana en esa direccion",
            incoming="possible?",
        )
        == "Si, es posible entregar dos botellas por semana en esa direccion"
    )
    assert (
        session._coalesce_partial_transcript(
            previous="Hola, llamo para confirmar",
            incoming="Hola, llamo para confirmar la entrega",
        )
        == "Hola, llamo para confirmar la entrega"
    )


def test_receiver_loop_continues_across_turn_boundaries() -> None:
    session = object.__new__(AgentGeminiSession)
    session._stop_requested = False
    session._pending_transcripts = {}
    session._agent_turn_fragments = []
    session._last_status = ""

    audio_events: list[bytes] = []

    async def _on_audio_output(audio: bytes) -> None:
        audio_events.append(audio)
        if len(audio_events) >= 2:
            session._stop_requested = True

    async def _on_transcript(role: str, text: str, is_final: bool) -> None:
        return

    async def _on_agent_status(status: str) -> None:
        return

    async def _on_interrupted() -> None:
        return

    session._on_audio_output = _on_audio_output
    session._on_transcript = _on_transcript
    session._on_agent_status = _on_agent_status
    session._on_interrupted = _on_interrupted

    class _FakeSession:
        def __init__(self) -> None:
            self._turn_index = 0
            self._turns = [
                [
                    SimpleNamespace(
                        data=b"turn-1",
                        server_content=SimpleNamespace(turn_complete=True),
                        go_away=None,
                        input_transcription=None,
                        output_transcription=None,
                    )
                ],
                [
                    SimpleNamespace(
                        data=b"turn-2",
                        server_content=SimpleNamespace(turn_complete=True),
                        go_away=None,
                        input_transcription=None,
                        output_transcription=None,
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
        await session._receiver_loop(_FakeSession())

    asyncio.run(_run())

    assert audio_events == [b"turn-1", b"turn-2"]


def test_text_fallback_is_buffered_when_transcription_missing() -> None:
    session, _, transcripts = _build_test_session()

    async def _run() -> None:
        seen: set[str] = set()
        await session._ingest_text_candidate(
            role="agent",
            text="Claro, puedo ayudarle con ese pedido.",
            seen_signatures=seen,
        )
        assert transcripts == []
        assert session._pending_transcripts == {"agent": "Claro, puedo ayudarle con ese pedido."}

        await session._flush_pending_transcript(role="agent")

    asyncio.run(_run())

    assert transcripts == [("agent", "Claro, puedo ayudarle con ese pedido.", True)]


def test_text_fallback_can_upgrade_sparse_transcription_candidate() -> None:
    session, _, _ = _build_test_session()

    async def _run() -> None:
        seen: set[str] = set()
        await session._ingest_transcription_candidate(
            role="agent",
            tx_obj=SimpleNamespace(text="possible?"),
            seen_signatures=seen,
        )
        await session._ingest_text_candidate(
            role="agent",
            text="Yes, we can arrange two bottles per week for that address.",
            seen_signatures=seen,
        )

    asyncio.run(_run())

    assert (
        session._pending_transcripts.get("agent")
        == "Yes, we can arrange two bottles per week for that address."
    )


def test_text_fallback_is_ignored_if_same_text_already_final() -> None:
    session, _, transcripts = _build_test_session()

    async def _run() -> None:
        seen: set[str] = set()
        await session._ingest_transcription_candidate(
            role="agent",
            tx_obj=SimpleNamespace(text="Confirmed.", finished=True),
            seen_signatures=seen,
        )
        await session._ingest_text_candidate(
            role="agent",
            text="Confirmed.",
            seen_signatures=seen,
        )
        await session._flush_pending_transcript(role="agent")

    asyncio.run(_run())

    assert transcripts == [("agent", "Confirmed.", True)]
    assert session._pending_transcripts.get("agent") is None


def test_agent_final_transcript_is_emitted_on_boundary_not_immediately() -> None:
    session, _, transcripts = _build_test_session()

    async def _run() -> None:
        seen: set[str] = set()
        await session._ingest_transcription_candidate(
            role="agent",
            tx_obj=SimpleNamespace(text="Possible?", finished=True),
            seen_signatures=seen,
        )
        assert transcripts == []
        assert session._pending_transcripts.get("agent") == "Possible?"
        await session._flush_pending_transcript(role="agent")

    asyncio.run(_run())

    assert transcripts == [("agent", "Possible?", True)]


def test_agent_fragments_merge_into_single_turn_text() -> None:
    session = object.__new__(AgentGeminiSession)
    session._agent_turn_fragments = []

    session._add_agent_fragment("Possible?")
    session._add_agent_fragment("Yes, it is possible")
    session._add_agent_fragment("we can do two bottles per week")
    merged = session._build_agent_turn_text()

    assert "two bottles per week" in merged.lower()


def test_agent_fragments_keep_leading_context_when_split() -> None:
    session = object.__new__(AgentGeminiSession)
    session._agent_turn_fragments = []

    session._add_agent_fragment("We need to order two bottles a week for the following")
    session._add_agent_fragment("address is C/ Frigola - PTA 26, Paterna.")
    session._add_agent_fragment("Is that something you can help with?")

    merged = session._build_agent_turn_text()
    merged_lower = merged.lower()

    assert "we need to order two bottles a week for the following" in merged_lower
    assert "address is c/ frigola - pta 26, paterna." in merged_lower
    assert "is that something you can help with?" in merged_lower


def test_short_greeting_fragment_is_preserved_in_merged_turn() -> None:
    session = object.__new__(AgentGeminiSession)
    session._agent_turn_fragments = []

    session._add_agent_fragment("Good morning.")
    session._add_agent_fragment("to set up an order for two bottles of water per week.")
    merged = session._build_agent_turn_text()

    assert "good morning" in merged.lower()
    assert "two bottles of water per week" in merged.lower()


def test_late_greeting_fragment_is_prepended_when_turn_starts_with_orphan_word() -> None:
    session = object.__new__(AgentGeminiSession)
    session._agent_turn_fragments = []

    session._add_agent_fragment("of two bottles of water a week. The address is C/ Frigola - PTA 26, Paterna.")
    session._add_agent_fragment("Hello there")

    merged = session._build_agent_turn_text().lower()
    assert merged.startswith("hello there")
    assert "of two bottles of water a week" in merged


def test_model_turn_text_candidate_upgrades_truncated_output_transcription() -> None:
    session, _, _ = _build_test_session()

    async def _run() -> None:
        seen: set[str] = set()
        await session._ingest_transcription_candidate(
            role="agent",
            tx_obj=SimpleNamespace(text="of two bottles of water a week."),
            seen_signatures=seen,
        )

        server_content = SimpleNamespace(
            model_turn=SimpleNamespace(
                parts=[
                    SimpleNamespace(
                        text="Hello there, I want to set up an order of two bottles of water a week.",
                    )
                ]
            )
        )
        for candidate in session._extract_model_turn_text_candidates(server_content):
            await session._ingest_text_candidate(
                role="agent",
                text=candidate,
                seen_signatures=seen,
            )

    asyncio.run(_run())

    merged = session._pending_transcripts.get("agent", "").lower()
    assert merged.startswith("hello there")
    assert "two bottles of water a week" in merged


def test_live_config_uses_single_audio_response_modality() -> None:
    session = object.__new__(AgentGeminiSession)
    session.system_prompt = "prompt"
    session.target_language_code = "es-US"
    session.voice_name = "Aoede"

    config = session._build_live_config()

    assert config["response_modalities"] == ["AUDIO"]
