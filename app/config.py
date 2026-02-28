"""Environment configuration for habla-core-gemini."""

from __future__ import annotations

import os


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


SERVICE_NAME = "habla-core-gemini"

SERVER_HOST = os.getenv("HOST", "0.0.0.0")
SERVER_PORT = _env_int("PORT", 8080)
PUBLIC_URL = os.getenv("PUBLIC_URL", "")

# Twilio (required for full Agent Mode PSTN calling)
TWILIO_ACCOUNT_SID = os.getenv("TWILIO_ACCOUNT_SID", "")
TWILIO_AUTH_TOKEN = os.getenv("TWILIO_AUTH_TOKEN", "")
TWILIO_FROM_NUMBER = os.getenv("TWILIO_FROM_NUMBER", "")
TWILIO_API_SID = os.getenv("TWILIO_API_SID", "")
TWILIO_API_SECRET = os.getenv("TWILIO_API_SECRET", "")

# iOS request authentication
HABLA_SECRET = os.getenv("HABLA_SECRET", "")
HABLA_APP_BUNDLE_ID = os.getenv("HABLA_APP_BUNDLE_ID", "com.maximbilan.habla-ios")

# Shared caller-id ownership service
HABLA_ACCOUNTS_BASE_URL = os.getenv("HABLA_ACCOUNTS_BASE_URL", "").strip()
HABLA_ACCOUNTS_SERVICE_TOKEN = os.getenv("HABLA_ACCOUNTS_SERVICE_TOKEN", "").strip()
HABLA_ACCOUNTS_TIMEOUT_SECONDS = _env_float("HABLA_ACCOUNTS_TIMEOUT_SECONDS", 5.0)

# Gemini authentication and model
GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY", "")
GOOGLE_GENAI_USE_VERTEXAI = _env_bool("GOOGLE_GENAI_USE_VERTEXAI", False)
GOOGLE_CLOUD_PROJECT = os.getenv("GOOGLE_CLOUD_PROJECT", "")
GOOGLE_CLOUD_LOCATION = os.getenv("GOOGLE_CLOUD_LOCATION", "us-central1")

GEMINI_MODEL = os.getenv(
    "GEMINI_MODEL",
    "",
)
GEMINI_VOICE_NAME = os.getenv("GEMINI_VOICE_NAME", "Aoede")
GEMINI_VOICE_NAME_FEMALE = os.getenv("GEMINI_VOICE_NAME_FEMALE", GEMINI_VOICE_NAME)
GEMINI_VOICE_NAME_MALE = os.getenv("GEMINI_VOICE_NAME_MALE", GEMINI_VOICE_NAME)
AGENT_TEXT_MODEL = os.getenv("AGENT_TEXT_MODEL", "gemini-2.5-flash")

# Protocol/audio defaults
DEFAULT_SOURCE_LANGUAGE = os.getenv("DEFAULT_SOURCE_LANGUAGE", "en-US")
DEFAULT_TARGET_LANGUAGE = os.getenv("DEFAULT_TARGET_LANGUAGE", "es-US")
IOS_AUDIO_SAMPLE_RATE = _env_int("IOS_AUDIO_SAMPLE_RATE", 16000)
GEMINI_AUDIO_SAMPLE_RATE = _env_int("GEMINI_AUDIO_SAMPLE_RATE", 24000)

# Runtime resilience settings
MAX_GEMINI_RECONNECT_ATTEMPTS = _env_int("MAX_GEMINI_RECONNECT_ATTEMPTS", 20)
GEMINI_RECONNECT_BACKOFF_SECONDS = _env_float("GEMINI_RECONNECT_BACKOFF_SECONDS", 0.75)
# Keep call-mode latency bounded under load by limiting buffered input audio.
# At 16 kHz mono PCM this default keeps <1s of queued audio.
AUDIO_QUEUE_MAX_CHUNKS = _env_int("AUDIO_QUEUE_MAX_CHUNKS", 32)
ENABLE_TEXT_EVENTS = _env_bool("ENABLE_TEXT_EVENTS", True)
AGENT_AUTO_END_DELAY_SECONDS = _env_float("AGENT_AUTO_END_DELAY_SECONDS", 2.7)
AGENT_TRANSCRIPT_DEDUPE_SECONDS = _env_float("AGENT_TRANSCRIPT_DEDUPE_SECONDS", 20.0)


def using_vertex_ai() -> bool:
    return GOOGLE_GENAI_USE_VERTEXAI


def resolve_gemini_live_model() -> str:
    """Return a model id that matches the selected Gemini endpoint mode."""
    configured = GEMINI_MODEL.strip()

    if using_vertex_ai():
        # Vertex Live currently expects gemini-live-* model names.
        if not configured:
            return "gemini-live-2.5-flash-native-audio"
        if configured.startswith("projects/"):
            return configured
        if configured.startswith("gemini-live-"):
            return configured
        if configured.startswith("gemini-2.5-flash-native-audio-preview"):
            return "gemini-live-2.5-flash-native-audio"
        if configured == "gemini-2.5-flash-native-audio":
            return "gemini-live-2.5-flash-native-audio"
        return configured

    if configured:
        return configured

    # AI Studio default.
    return "gemini-2.5-flash-native-audio-preview-09-2025"


def validate_runtime_configuration() -> None:
    """Raise ValueError if required credentials are missing."""
    if using_vertex_ai():
        if not GOOGLE_CLOUD_PROJECT:
            raise ValueError("GOOGLE_CLOUD_PROJECT is required when GOOGLE_GENAI_USE_VERTEXAI=TRUE")
        if not GOOGLE_CLOUD_LOCATION:
            raise ValueError("GOOGLE_CLOUD_LOCATION is required when GOOGLE_GENAI_USE_VERTEXAI=TRUE")
        return

    if not GOOGLE_API_KEY:
        raise ValueError("GOOGLE_API_KEY is required when GOOGLE_GENAI_USE_VERTEXAI=FALSE")


def twilio_enabled() -> bool:
    has_valid_api_key_pair = bool(
        TWILIO_API_SID
        and TWILIO_API_SECRET
        and TWILIO_API_SID.strip().upper().startswith("SK")
    )
    return bool(TWILIO_ACCOUNT_SID and (TWILIO_AUTH_TOKEN or has_valid_api_key_pair))


def validate_twilio_client_configuration() -> None:
    has_any_api_key_pair = bool(TWILIO_API_SID and TWILIO_API_SECRET)
    has_valid_api_key_pair = bool(
        TWILIO_API_SID
        and TWILIO_API_SECRET
        and TWILIO_API_SID.strip().upper().startswith("SK")
    )
    if not twilio_enabled():
        if has_any_api_key_pair and not has_valid_api_key_pair:
            raise ValueError(
                "Twilio API key auth is misconfigured: TWILIO_API_SID must start with 'SK' "
                "when used with TWILIO_API_SECRET. Alternatively set TWILIO_AUTH_TOKEN."
            )
        raise ValueError(
            "Twilio is not configured. Set TWILIO_ACCOUNT_SID plus TWILIO_AUTH_TOKEN "
            "(or TWILIO_API_SID/TWILIO_API_SECRET)."
        )


def validate_twilio_configuration() -> None:
    validate_twilio_client_configuration()
    if not TWILIO_FROM_NUMBER:
        raise ValueError("TWILIO_FROM_NUMBER is required for outbound calls")
    if not PUBLIC_URL:
        raise ValueError("PUBLIC_URL is required for Twilio webhook/media stream callbacks")
