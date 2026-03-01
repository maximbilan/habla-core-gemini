"""Language helpers for translation session validation and prompting."""

from __future__ import annotations

from dataclasses import dataclass

from app.config import (
    DEFAULT_SOURCE_LANGUAGE,
    DEFAULT_TARGET_LANGUAGE,
    GEMINI_VOICE_NAME,
    GEMINI_VOICE_NAME_FEMALE,
    GEMINI_VOICE_NAME_MALE,
)


@dataclass(frozen=True)
class SupportedLanguage:
    code: str
    name: str
    locale: str

    @property
    def label(self) -> str:
        if self.locale:
            return f"{self.name} ({self.locale})"
        return self.name


SUPPORTED_LANGUAGES: tuple[SupportedLanguage, ...] = (
    SupportedLanguage(code="en-US", name="English", locale="US"),
    SupportedLanguage(code="en-GB", name="English", locale="UK"),
    SupportedLanguage(code="en-AU", name="English", locale="Australia"),
    SupportedLanguage(code="en-IN", name="English", locale="India"),
    SupportedLanguage(code="es-US", name="Spanish", locale="US"),
    SupportedLanguage(code="fr-FR", name="French", locale="France"),
    SupportedLanguage(code="de-DE", name="German", locale="Germany"),
    SupportedLanguage(code="it-IT", name="Italian", locale="Italy"),
    SupportedLanguage(code="pt-BR", name="Portuguese", locale="Brazil"),
    SupportedLanguage(code="hi-IN", name="Hindi", locale="India"),
)

_ALIAS_TO_CANONICAL = {
    "en": "en-US",
    "es": "es-US",
    "fr": "fr-FR",
    "de": "de-DE",
    "it": "it-IT",
    "pt": "pt-BR",
    "hi": "hi-IN",
}

VOICE_GENDER_FEMALE = "female"
VOICE_GENDER_MALE = "male"
SUPPORTED_VOICE_GENDERS = {
    VOICE_GENDER_FEMALE,
    VOICE_GENDER_MALE,
}

_BY_CANONICAL = {
    lang.code.lower(): lang
    for lang in SUPPORTED_LANGUAGES
}


def _normalize_language_code(code: str) -> str:
    return code.strip().replace("_", "-").lower()


def resolve_supported_language(code: str) -> SupportedLanguage | None:
    normalized = _normalize_language_code(code)
    canonical = _ALIAS_TO_CANONICAL.get(normalized, normalized)
    return _BY_CANONICAL.get(canonical)


def resolve_translation_languages(source_language: str, target_language: str) -> tuple[str, str]:
    source = resolve_supported_language(source_language)
    target = resolve_supported_language(target_language)

    if not source:
        raise ValueError(f"Unsupported source_language '{source_language}'")
    if not target:
        raise ValueError(f"Unsupported target_language '{target_language}'")
    if source.code == target.code:
        raise ValueError("source_language and target_language must be different")

    return source.code, target.code


def build_translation_system_prompt(source_language: str, target_language: str) -> str:
    source = resolve_supported_language(source_language)
    target = resolve_supported_language(target_language)
    source_label = source.label if source else source_language
    target_label = target.label if target else target_language

    return (
        "You are a real-time speech translator. "
        f"Listen to spoken {source_label} and translate it into natural {target_label}. "
        "Respond only with the translated speech. "
        "Do not add commentary, explanations, or extra phrases. "
        "Preserve tone, intent, and emotional nuance. "
        "Respond in short, immediate chunks instead of waiting for full sentences. "
        "For long speech, break the translation into short phrases and deliver each "
        "phrase as soon as it is clear. Keep each response concise and end right "
        "after the translated content."
    )


def supported_languages_payload() -> list[dict[str, str]]:
    return [
        {
            "code": lang.code,
            "name": lang.name,
            "locale": lang.locale,
            "default_voice_id": GEMINI_VOICE_NAME,
        }
        for lang in SUPPORTED_LANGUAGES
    ]


def normalize_voice_gender(voice_gender: str | None) -> str | None:
    if voice_gender is None:
        return None

    normalized = voice_gender.strip().lower()
    if not normalized:
        return None

    if normalized not in SUPPORTED_VOICE_GENDERS:
        raise ValueError("voice_gender must be either 'female' or 'male'")

    return normalized


def resolve_voice_name(voice_gender: str | None) -> str:
    normalized = normalize_voice_gender(voice_gender)
    if normalized == VOICE_GENDER_FEMALE:
        return GEMINI_VOICE_NAME_FEMALE
    if normalized == VOICE_GENDER_MALE:
        return GEMINI_VOICE_NAME_MALE
    return GEMINI_VOICE_NAME


def default_translation_languages() -> tuple[str, str]:
    source = resolve_supported_language(DEFAULT_SOURCE_LANGUAGE)
    target = resolve_supported_language(DEFAULT_TARGET_LANGUAGE)
    source_code = source.code if source else SUPPORTED_LANGUAGES[0].code
    target_code = target.code if target else SUPPORTED_LANGUAGES[4].code
    if source_code == target_code:
        target_code = SUPPORTED_LANGUAGES[4].code
    return source_code, target_code
