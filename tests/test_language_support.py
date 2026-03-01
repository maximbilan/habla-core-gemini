from app.language_support import (
    build_translation_system_prompt,
    normalize_voice_gender,
    resolve_voice_name,
)


def test_normalize_voice_gender_accepts_none_and_known_values() -> None:
    assert normalize_voice_gender(None) is None
    assert normalize_voice_gender("female") == "female"
    assert normalize_voice_gender(" MALE ") == "male"


def test_normalize_voice_gender_rejects_invalid_value() -> None:
    try:
        normalize_voice_gender("robot")
    except ValueError as exc:
        assert "voice_gender must be either 'female' or 'male'" in str(exc)
    else:
        raise AssertionError("Expected ValueError")


def test_resolve_voice_name_defaults_to_configured_voice() -> None:
    assert resolve_voice_name(None)
    assert resolve_voice_name("female")
    assert resolve_voice_name("male")


def test_build_translation_system_prompt_is_concise_for_fast_call_mode() -> None:
    prompt = build_translation_system_prompt("en-US", "es-US").lower()
    assert "real-time speech translator" in prompt
    assert "respond only with translated speech" in prompt
    assert "never say a language is unsupported" in prompt
    assert "wait silently for more audio" in prompt
    assert "deliver short translated chunks immediately" in prompt
