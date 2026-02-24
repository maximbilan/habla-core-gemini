from __future__ import annotations

from app.agent_manager import AgentCallManager


def test_control_transcript_payload_detection() -> None:
    manager = object.__new__(AgentCallManager)

    assert manager._is_control_transcript_payload("[Additional instruction from caller]: be polite")
    assert manager._is_control_transcript_payload('{"type":"interrupted"}')
    assert manager._is_control_transcript_payload('{"event":"status","status":"thinking"}')
    assert not manager._is_control_transcript_payload("Hola, estoy llamando para confirmar una cita")


def test_repetition_detector_flags_near_duplicate_agent_turns() -> None:
    manager = object.__new__(AgentCallManager)
    manager._recent_agent_turns_normalized = []

    first = "Hola, llamo de parte de Maxim para confirmar la cita de manana."
    second = "Hola, llamo de parte de Maxim para confirmar su cita de manana."

    assert manager._is_repetitive_agent_turn(first) is False
    assert manager._is_repetitive_agent_turn(second) is True

