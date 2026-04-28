from __future__ import annotations

import pytest

from app import config


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        ("", "gemini-3.1-flash-live-preview"),
        ("gemini-2.5-flash-native-audio-preview-09-2025", "gemini-3.1-flash-live-preview"),
        ("gemini-2.5-flash-native-audio", "gemini-3.1-flash-live-preview"),
        ("gemini-live-2.5-flash-native-audio", "gemini-live-2.5-flash-native-audio"),
        (
            "projects/demo/locations/us-central1/publishers/google/models/gemini-3.1-flash-live-preview",
            "projects/demo/locations/us-central1/publishers/google/models/gemini-3.1-flash-live-preview",
        ),
    ],
)
def test_resolve_gemini_live_model_vertex_mappings(
    monkeypatch: pytest.MonkeyPatch,
    configured: str,
    expected: str,
) -> None:
    monkeypatch.setattr(config, "GOOGLE_GENAI_USE_VERTEXAI", True)
    monkeypatch.setattr(config, "GEMINI_MODEL", configured)

    assert config.resolve_gemini_live_model() == expected
