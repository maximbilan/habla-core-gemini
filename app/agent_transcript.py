"""Transcript store and optional call-language -> English translation for Agent Mode."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

from app.config import AGENT_TEXT_MODEL, GOOGLE_API_KEY, GOOGLE_CLOUD_LOCATION, GOOGLE_CLOUD_PROJECT, using_vertex_ai

try:
    from google import genai
except ImportError as exc:  # pragma: no cover
    raise RuntimeError("google-genai is required") from exc

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class TranscriptEntry:
    role: str
    text_original: str
    text_en: str | None = None
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class TranscriptService:
    def __init__(self, source_language_label: str) -> None:
        self.entries: list[TranscriptEntry] = []
        self._source_language_label = source_language_label

        if using_vertex_ai():
            self._client = genai.Client(
                vertexai=True,
                project=GOOGLE_CLOUD_PROJECT,
                location=GOOGLE_CLOUD_LOCATION,
            )
        else:
            self._client = genai.Client(api_key=GOOGLE_API_KEY)

    def add_entry(self, role: str, text_original: str) -> TranscriptEntry:
        entry = TranscriptEntry(role=role, text_original=text_original)
        self.entries.append(entry)
        return entry

    async def translate_to_english(self, source_text: str) -> str:
        prompt = (
            f"Translate the following text from {self._source_language_label} to English. "
            "Return only the translation with no additional commentary.\n\n"
            f"{source_text}"
        )

        try:
            response = await self._client.aio.models.generate_content(
                model=AGENT_TEXT_MODEL,
                contents=prompt,
            )
            text = self._extract_text(response)
            return text or source_text
        except Exception as exc:
            logger.warning("Agent transcript translation failed: %s", exc)
            return source_text

    def _extract_text(self, response) -> str:
        text = getattr(response, "text", None)
        if isinstance(text, str) and text.strip():
            return text.strip()

        candidates = getattr(response, "candidates", None)
        if not candidates:
            return ""

        for candidate in candidates:
            content = getattr(candidate, "content", None)
            if not content:
                continue
            parts = getattr(content, "parts", None) or []
            for part in parts:
                part_text = getattr(part, "text", None)
                if isinstance(part_text, str) and part_text.strip():
                    return part_text.strip()

        return ""
